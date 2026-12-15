from __future__ import annotations

import hashlib
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .database import Database
from .models import EventState, Notification, RoutingTarget
from .security import redact_data, redact_text

FINAL_STATES = {
    EventState.DRAFT.value,
    EventState.SENT.value,
    EventState.DRY_RUN.value,
    EventState.IGNORED.value,
    EventState.DEAD_LETTER.value,
}
MAX_CLEANUP_BATCHES_PER_RULE = 20


class Repository:
    def __init__(self, database: Database) -> None:
        self.db = database

    async def claim_event(self, notification: Notification) -> int | None:
        now = time.time()
        observed_at = notification.observed_at or now
        raw = dict(notification.raw)
        raw["_adapter_timing"] = {
            "source_created_at": notification.created_at,
            "observed_at": observed_at,
        }
        raw["_adapter_notification"] = {
            "post_author_uid": notification.post_author_uid,
            "explicit_wake": notification.explicit_wake,
            "image_urls": notification.image_urls[:20],
        }
        raw["_adapter_identity"] = {
            "sender_uid_verified": notification.sender_uid_verified,
            "sender_identity_key": notification.sender_identity_key,
        }
        raw_json = json.dumps(
            redact_data(raw),
            ensure_ascii=False,
            separators=(",", ":"),
        )
        async with self.db.transaction() as connection:
            cursor = await connection.execute(
                """
                INSERT OR IGNORE INTO incoming_events(
                    profile_id, external_event_id, external_comment_id,
                    notification_id, event_type, status, sender_uid,
                    sender_nickname, post_id, root_comment_id, parent_comment_id,
                    content, raw_json, discovered_at, claimed_at, updated_at,
                    delivery_mode, account_uid
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    notification.profile_id,
                    notification.external_event_id,
                    notification.external_comment_id,
                    notification.notification_id,
                    notification.event_type.value,
                    EventState.CLAIMED.value,
                    str(notification.sender_uid),
                    notification.sender_nickname,
                    notification.post_id,
                    notification.root_comment_id,
                    notification.parent_comment_id,
                    notification.content,
                    raw_json,
                    observed_at,
                    now,
                    now,
                    notification.delivery_mode,
                    notification.account_uid,
                ),
            )
            if cursor.rowcount != 1:
                return None
            await connection.execute(
                """
                INSERT OR IGNORE INTO processed_event_keys(
                    profile_id, event_key, key_type, created_at
                ) VALUES (?, ?, 'notification', ?)
                """,
                (notification.profile_id, notification.external_event_id, now),
            )
            return int(cursor.lastrowid)

    async def claim_retry_event(self, notification: Notification) -> int | None:
        now = time.time()
        async with self.db.transaction() as connection:
            cursor = await connection.execute(
                """
                UPDATE incoming_events
                SET status = 'claimed', claimed_at = ?, updated_at = ?,
                    retry_reason = error, error = '', next_retry_at = NULL
                WHERE profile_id = ? AND external_event_id = ?
                  AND status = 'retry_wait'
                  AND COALESCE(next_retry_at, 0) <= ?
                """,
                (
                    now,
                    now,
                    notification.profile_id,
                    notification.external_event_id,
                    now,
                ),
            )
            if cursor.rowcount != 1:
                return None
            row = await connection.execute(
                """
                SELECT id FROM incoming_events
                WHERE profile_id = ? AND external_event_id = ?
                """,
                (notification.profile_id, notification.external_event_id),
            )
            result = await row.fetchone()
            return int(result["id"]) if result else None

    async def is_event_queueable(self, profile_id: str, external_event_id: str) -> bool:
        row = await self.db.fetchone(
            """
            SELECT status, next_retry_at
            FROM incoming_events
            WHERE profile_id = ? AND external_event_id = ?
            """,
            (profile_id, external_event_id),
        )
        if row is None:
            return True
        return (
            str(row["status"]) == EventState.RETRY_WAIT.value
            and float(row["next_retry_at"] or 0) <= time.time()
        )

    async def event_exists(
        self, profile_id: str, external_event_id: str, comment_id: str = ""
    ) -> bool:
        row = await self.db.fetchone(
            """
            SELECT 1 FROM incoming_events WHERE profile_id = ? AND
            (external_event_id = ? OR (? != '' AND external_comment_id = ?))
            """,
            (profile_id, external_event_id, comment_id, comment_id),
        )
        return row is not None

    async def notification_cursor(
        self,
        profile_id: str,
        event_type: str,
    ) -> str | None:
        row = await self.db.fetchone(
            """
            SELECT last_event_id FROM notification_cursors
            WHERE profile_id = ? AND event_type = ?
            """,
            (profile_id, event_type),
        )
        return str(row["last_event_id"]) if row is not None else None

    async def initialize_notification_cursor(
        self,
        profile_id: str,
        event_type: str,
        last_event_id: str,
    ) -> bool:
        now = time.time()
        cursor = await self.db.execute(
            """
            INSERT OR IGNORE INTO notification_cursors(
                profile_id, event_type, last_event_id, initialized_at, updated_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (profile_id, event_type, str(last_event_id), now, now),
        )
        return cursor.rowcount == 1

    async def start_initial_scan(
        self,
        profile: str,
        kind: str,
        newest: str,
        count: int,
    ) -> None:
        now = time.time()
        async with self.db.transaction() as db:
            changed = await db.execute(
                "INSERT OR IGNORE INTO notification_cursors VALUES (?, ?, ?, ?, ?)",
                (profile, kind, newest, now, now),
            )
            if changed.rowcount and count:
                await db.execute(
                    """INSERT OR IGNORE INTO notification_backfills
                    (profile_id,event_type,boundary_event_id,next_offset,started_at,updated_at,
                     remaining,anchor_id) VALUES (?,?,'',0,?,?,?,?)""",
                    (profile, kind + ":initial", now, now, count, newest),
                )

    async def save_initial_scan(
        self,
        profile: str,
        kind: str,
        offset: int,
        remaining: int,
        anchor: str,
        *,
        unread_head: str = "",
    ) -> None:
        if remaining <= 0:
            await self.db.execute(
                "DELETE FROM notification_backfills WHERE profile_id=? AND event_type=?",
                (profile, kind + ":initial"),
            )
            return
        await self.db.execute(
            """UPDATE notification_backfills SET next_offset=?,remaining=?,
               anchor_id=?,boundary_event_id=?,updated_at=? WHERE profile_id=? AND event_type=?""",
            (offset, remaining, anchor, unread_head, time.time(), profile, kind + ":initial"),
        )

    async def advance_notification_cursor(
        self,
        profile_id: str,
        event_type: str,
        previous_event_id: str,
        last_event_id: str,
    ) -> bool:
        cursor = await self.db.execute(
            """
            UPDATE notification_cursors
            SET last_event_id = ?, updated_at = ?
            WHERE profile_id = ? AND event_type = ? AND last_event_id = ?
            """,
            (
                str(last_event_id),
                time.time(),
                profile_id,
                event_type,
                str(previous_event_id),
            ),
        )
        return cursor.rowcount == 1

    async def notification_backfill(
        self,
        profile_id: str,
        event_type: str,
    ) -> dict[str, Any] | None:
        row = await self.db.fetchone(
            """
            SELECT boundary_event_id, next_offset, started_at, updated_at, remaining, anchor_id
            FROM notification_backfills
            WHERE profile_id = ? AND event_type = ?
            """,
            (profile_id, event_type),
        )
        return dict(row) if row is not None else None

    async def advance_notification_cursor_with_backfill(
        self,
        profile_id: str,
        event_type: str,
        previous_event_id: str,
        last_event_id: str,
        *,
        next_offset: int,
    ) -> bool:
        """Advance the live cursor while durably retaining an older scan gap."""

        now = time.time()
        safe_offset = max(0, int(next_offset))
        async with self.db.transaction() as connection:
            cursor = await connection.execute(
                """
                UPDATE notification_cursors
                SET last_event_id = ?, updated_at = ?
                WHERE profile_id = ? AND event_type = ? AND last_event_id = ?
                """,
                (
                    str(last_event_id),
                    now,
                    profile_id,
                    event_type,
                    str(previous_event_id),
                ),
            )
            if cursor.rowcount != 1:
                return False
            existing_cursor = await connection.execute(
                """
                SELECT boundary_event_id, next_offset
                FROM notification_backfills
                WHERE profile_id = ? AND event_type = ?
                """,
                (profile_id, event_type),
            )
            existing = await existing_cursor.fetchone()
            if existing is None:
                await connection.execute(
                    """
                    INSERT INTO notification_backfills(
                        profile_id, event_type, boundary_event_id,
                        next_offset, started_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        profile_id,
                        event_type,
                        str(previous_event_id),
                        safe_offset,
                        now,
                        now,
                    ),
                )
            else:
                # A newer burst can open another gap in front of an older one.
                # Keep the oldest boundary and rewind the offset so the two gaps
                # are drained as one continuous range instead of dropping the
                # newly created middle section.
                await connection.execute(
                    """
                    UPDATE notification_backfills
                    SET next_offset = MIN(next_offset, ?), updated_at = ?
                    WHERE profile_id = ? AND event_type = ?
                    """,
                    (safe_offset, now, profile_id, event_type),
                )
        return True

    async def advance_notification_backfill(
        self,
        profile_id: str,
        event_type: str,
        boundary_event_id: str,
        *,
        next_offset: int,
    ) -> bool:
        cursor = await self.db.execute(
            """
            UPDATE notification_backfills
            SET next_offset = ?, updated_at = ?
            WHERE profile_id = ? AND event_type = ? AND boundary_event_id = ?
            """,
            (
                max(0, int(next_offset)),
                time.time(),
                profile_id,
                event_type,
                str(boundary_event_id),
            ),
        )
        return cursor.rowcount == 1

    async def clear_notification_backfill(
        self,
        profile_id: str,
        event_type: str,
        boundary_event_id: str,
    ) -> bool:
        cursor = await self.db.execute(
            """
            DELETE FROM notification_backfills
            WHERE profile_id = ? AND event_type = ? AND boundary_event_id = ?
            """,
            (profile_id, event_type, str(boundary_event_id)),
        )
        return cursor.rowcount == 1

    async def mark_event(
        self,
        event_id: int,
        state: EventState,
        *,
        reply_text: str | None = None,
        error: str = "",
        generated_ms: int | None = None,
        should_filter: bool | None = None,
    ) -> None:
        now = time.time()
        completed_at = now if state.value in FINAL_STATES else None
        reply_hash = _content_hash(reply_text) if reply_text else ""
        await self.db.execute(
            """
            UPDATE incoming_events
            SET status = ?,
                reply_text = COALESCE(?, reply_text),
                reply_hash = CASE WHEN ? != '' THEN ? ELSE reply_hash END,
                error = ?,
                generated_ms = COALESCE(?, generated_ms),
                should_filter = COALESCE(?, should_filter),
                completed_at = COALESCE(?, completed_at),
                updated_at = ?
            WHERE id = ?
            """,
            (
                state.value,
                reply_text,
                reply_hash,
                reply_hash,
                redact_text(error)[:2000],
                generated_ms,
                int(should_filter) if should_filter is not None else None,
                completed_at,
                now,
                event_id,
            ),
        )

    async def schedule_retry(
        self,
        event_id: int,
        error: str,
        *,
        max_retries: int,
        retry_after: float = 0,
        generated_ms: int | None = None,
        before_dispatch_only: bool = False,
    ) -> EventState | None:
        now = time.time()
        async with self.db.transaction() as connection:
            cursor = await connection.execute(
                """SELECT retry_count, status,
                          EXISTS (SELECT 1 FROM feed_candidates
                                  WHERE incoming_event_id=incoming_events.id
                                    AND status IN ('pending','sending','send_unknown','sent'))
                             AS review_owned
                   FROM incoming_events WHERE id=?""",
                (event_id,),
            )
            row = await cursor.fetchone()
            if row is None:
                return None
            current_state = str(row["status"])
            # The host pipeline can outlive a cancelled worker. Only the review
            # queue can advance a pending candidate, even on a late send failure.
            if before_dispatch_only and current_state in {
                EventState.DISPATCHED.value,
                EventState.GENERATED.value,
            }:
                return EventState(current_state)
            # Automatic sends also pass through GENERATED before a retryable 429.
            if row["review_owned"] or current_state in {
                EventState.DRAFT.value,
                EventState.RETRY_WAIT.value,
                EventState.SEND_UNKNOWN.value,
                EventState.SENT.value,
                EventState.DRY_RUN.value,
                EventState.IGNORED.value,
                EventState.DEAD_LETTER.value,
            }:
                return EventState(current_state)
            retry_count = int(row["retry_count"])
            if retry_count >= max(0, max_retries):
                await connection.execute(
                    """
                    UPDATE incoming_events
                    SET status = 'dead_letter', error = ?, completed_at = ?,
                        next_retry_at = NULL, updated_at = ?, generated_ms=COALESCE(?,generated_ms)
                    WHERE id = ?
                    """,
                    (redact_text(error)[:2000], now, now, generated_ms, event_id),
                )
                return EventState.DEAD_LETTER
            delay = max(retry_after, min(1800, 30 * (2**retry_count)))
            await connection.execute(
                """
                UPDATE incoming_events
                SET status = 'retry_wait', error = ?, retry_count = retry_count + 1,
                    next_retry_at = ?, updated_at = ?, generated_ms=COALESCE(?,generated_ms)
                WHERE id = ?
                """,
                (redact_text(error)[:2000], now + delay, now, generated_ms, event_id),
            )
            return EventState.RETRY_WAIT

    async def defer_event(self, event_id: int, error: str, *, delay_seconds: float) -> None:
        now = time.time()
        await self.db.execute(
            """
            UPDATE incoming_events
            SET status = 'retry_wait', error = ?, next_retry_at = ?,
                completed_at = NULL, updated_at = ?
            WHERE id = ?
            """,
            (
                redact_text(error)[:2000],
                now + max(1.0, delay_seconds),
                now,
                event_id,
            ),
        )

    async def recoverable_events(
        self, limit: int = 50, *, profile_id: str = ""
    ) -> list[dict[str, Any]]:
        now = time.time()
        rows = await self.db.fetchall(
            """
            SELECT * FROM incoming_events
            WHERE (? = '' OR profile_id = ?)
              AND (
                status IN ('claimed', 'context_ready', 'dispatched')
                OR (status = 'retry_wait' AND COALESCE(next_retry_at, 0) <= ?)
              )
            ORDER BY updated_at ASC
            LIMIT ?
            """,
            (profile_id, profile_id, now, max(1, min(limit, 500))),
        )
        return [dict(row) for row in rows]

    async def due_retry_events(
        self, limit: int = 50, *, profile_id: str = ""
    ) -> list[dict[str, Any]]:
        rows = await self.db.fetchall(
            """
            SELECT * FROM incoming_events
            WHERE (? = '' OR profile_id = ?)
              AND status = 'retry_wait'
              AND COALESCE(next_retry_at, 0) <= ?
            ORDER BY next_retry_at ASC, updated_at ASC
            LIMIT ?
            """,
            (
                profile_id,
                profile_id,
                time.time(),
                max(1, min(limit, 500)),
            ),
        )
        return [dict(row) for row in rows]

    async def is_self_comment(self, profile_id: str, external_comment_id: str) -> bool:
        row = await self.db.fetchone(
            """
            SELECT 1 FROM self_comment_ids
            WHERE profile_id = ? AND external_comment_id = ?
            """,
            (profile_id, external_comment_id),
        )
        return row is not None

    async def cache_visual_context(
        self,
        *,
        profile_id: str,
        post_id: str,
        source: str,
        image_fingerprint: str,
        image_hosts: list[str],
        image_count: int,
        caption: str,
        provider_id: str,
        model: str,
        ttl_seconds: int,
        owner_uid: str = "",
        owner_nickname: str = "",
        owner_role: str = "unknown",
        now: float | None = None,
    ) -> dict[str, Any]:
        """Reuse or persist one immutable, bounded visual description."""
        current = float(now if now is not None else time.time())
        safe_ttl = max(60, min(int(ttl_seconds), 7 * 86400))
        safe_caption = str(caption or "").strip()[:4000]
        if not safe_caption:
            raise ValueError("视觉上下文描述不能为空")
        if not profile_id or not post_id or not image_fingerprint:
            raise ValueError("视觉上下文缺少账号、帖子或图片指纹")
        safe_owner_uid = str(owner_uid or "")[:80]
        safe_owner_nickname = str(owner_nickname or "")[:80]
        safe_owner_role = str(owner_role or "unknown")[:32]
        if safe_owner_role not in {"current_sender", "post_author", "unknown"}:
            safe_owner_role = "unknown"
        caption_hash = hashlib.sha256(safe_caption.encode("utf-8")).hexdigest()
        async with self.db.transaction() as connection:
            cursor = await connection.execute(
                """
                SELECT * FROM visual_contexts
                WHERE profile_id = ? AND post_id = ? AND source = ?
                  AND image_fingerprint = ? AND caption_hash = ? AND expires_at > ?
                  AND owner_uid = ? AND owner_nickname = ? AND owner_role = ?
                ORDER BY expires_at DESC, id DESC
                LIMIT 1
                """,
                (
                    profile_id,
                    post_id,
                    source,
                    image_fingerprint,
                    caption_hash,
                    current,
                    safe_owner_uid,
                    safe_owner_nickname,
                    safe_owner_role,
                ),
            )
            existing = await cursor.fetchone()
            if existing is not None:
                return dict(existing)
            insert = await connection.execute(
                """
                INSERT INTO visual_contexts(
                    profile_id, post_id, source, image_fingerprint,
                    image_hosts_json, image_count, caption, caption_hash,
                    provider_id, model, created_at, expires_at,
                    owner_uid, owner_nickname, owner_role
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    profile_id,
                    post_id,
                    source,
                    image_fingerprint,
                    json.dumps(image_hosts[:20], ensure_ascii=False, separators=(",", ":")),
                    max(0, min(int(image_count), 20)),
                    safe_caption,
                    caption_hash,
                    str(provider_id or "")[:256],
                    str(model or "")[:256],
                    current,
                    current + safe_ttl,
                    safe_owner_uid,
                    safe_owner_nickname,
                    safe_owner_role,
                ),
            )
            if insert.lastrowid is None:
                raise RuntimeError("视觉上下文写入未返回记录 ID")
            visual_context_id = int(insert.lastrowid)
            row = await connection.execute(
                "SELECT * FROM visual_contexts WHERE id = ?",
                (visual_context_id,),
            )
            created = await row.fetchone()
            if created is None:
                raise RuntimeError("视觉上下文写入后无法读取")
            return dict(created)

    async def link_visual_context_to_event(
        self,
        incoming_event_id: int,
        visual_context_id: int,
        *,
        now: float | None = None,
    ) -> bool:
        current = float(now if now is not None else time.time())
        result = await self.db.execute(
            """
            INSERT INTO visual_context_event_links(
                incoming_event_id, visual_context_id, created_at
            )
            SELECT ?, id, ? FROM visual_contexts
            WHERE id = ? AND expires_at > ?
            ON CONFLICT(incoming_event_id) DO UPDATE SET
                visual_context_id = excluded.visual_context_id,
                created_at = excluded.created_at
            """,
            (int(incoming_event_id), current, int(visual_context_id), current),
        )
        return result.rowcount > 0

    async def visual_context_for_comment(
        self,
        profile_id: str,
        external_comment_ids: list[str] | tuple[str, ...],
        *,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        candidates = tuple(
            dict.fromkeys(
                str(value).strip() for value in external_comment_ids if str(value).strip()
            )
        )
        if not profile_id or not candidates:
            return None
        current = float(now if now is not None else time.time())
        placeholders = ",".join("?" for _ in candidates)
        priority_sql = " ".join(f"WHEN ? THEN {index}" for index, _ in enumerate(candidates))
        row = await self.db.fetchone(
            f"""
            SELECT visual_contexts.*,
                   visual_context_comment_links.external_comment_id AS bound_comment_id
            FROM visual_context_comment_links
            JOIN visual_contexts
              ON visual_contexts.id = visual_context_comment_links.visual_context_id
            WHERE visual_context_comment_links.profile_id = ?
              AND visual_context_comment_links.external_comment_id IN ({placeholders})
              AND visual_contexts.expires_at > ?
            ORDER BY CASE visual_context_comment_links.external_comment_id
                         {priority_sql}
                         ELSE {len(candidates)}
                     END,
                     visual_context_comment_links.created_at DESC
            LIMIT 1
            """,
            (profile_id, *candidates, current, *candidates),
        )
        return dict(row) if row is not None else None

    async def visual_context_for_post(
        self,
        profile_id: str,
        post_id: str,
        image_fingerprint: str,
        *,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        if not profile_id or not post_id or not image_fingerprint:
            return None
        current = float(now if now is not None else time.time())
        row = await self.db.fetchone(
            """
            SELECT * FROM visual_contexts
            WHERE profile_id = ? AND post_id = ? AND source = 'original_post'
              AND image_fingerprint = ? AND expires_at > ?
            ORDER BY expires_at DESC, id DESC
            LIMIT 1
            """,
            (profile_id, post_id, image_fingerprint, current),
        )
        return dict(row) if row is not None else None

    async def record_outgoing_attempt(
        self,
        profile_id: str,
        event_id: int | None,
        route: RoutingTarget,
        content: str,
        status: str,
        *,
        error: str = "",
        external_comment_id: str = "",
    ) -> int:
        now = time.time()
        cursor = await self.db.execute(
            """
            INSERT INTO outgoing_replies(
                profile_id, incoming_event_id, post_id, root_comment_id,
                parent_comment_id, external_comment_id, content, content_hash,
                status, attempted_at, confirmed_at, error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                profile_id,
                event_id,
                route.post_id,
                route.root_comment_id,
                route.parent_comment_id,
                external_comment_id,
                content,
                _content_hash(content),
                status,
                now,
                now if status == EventState.SENT.value else None,
                redact_text(error)[:2000],
            ),
        )
        return int(cursor.lastrowid)

    async def latest_outgoing_for_event(self, event_id: int) -> dict[str, Any] | None:
        row = await self.db.fetchone(
            """
            SELECT * FROM outgoing_replies
            WHERE incoming_event_id = ?
            ORDER BY attempted_at DESC, id DESC
            LIMIT 1
            """,
            (event_id,),
        )
        return dict(row) if row is not None else None

    async def confirm_outgoing(
        self,
        outgoing_id: int,
        external_comment_id: str,
    ) -> dict[str, Any]:
        row = await self.db.fetchone(
            """
            SELECT outgoing_replies.profile_id,
                   outgoing_replies.incoming_event_id,
                   outgoing_replies.post_id,
                   outgoing_replies.root_comment_id,
                   outgoing_replies.content_hash,
                   visual_context_event_links.visual_context_id
            FROM outgoing_replies
            LEFT JOIN visual_context_event_links
              ON visual_context_event_links.incoming_event_id =
                 outgoing_replies.incoming_event_id
            WHERE outgoing_replies.id = ?
            """,
            (outgoing_id,),
        )
        if row is None:
            raise ValueError("待确认发送记录不存在")
        now = time.time()
        async with self.db.transaction() as connection:
            await connection.execute(
                """
                UPDATE outgoing_replies
                SET external_comment_id = ?, status = 'sent', confirmed_at = ?, error = ''
                WHERE id = ?
                """,
                (external_comment_id, now, outgoing_id),
            )
            if external_comment_id:
                await connection.execute(
                    """
                    INSERT OR IGNORE INTO self_comment_ids(
                        profile_id, external_comment_id, post_id, root_comment_id,
                        content_hash, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["profile_id"],
                        external_comment_id,
                        row["post_id"],
                        row["root_comment_id"],
                        row["content_hash"],
                        now,
                    ),
                )
        result: dict[str, Any] = {
            "incoming_event_id": row["incoming_event_id"],
            "profile_id": row["profile_id"],
            "visual_context_id": None,
            "visual_context_error": "",
        }
        if external_comment_id and row["visual_context_id"] is not None:
            try:
                visual_context_id = int(row["visual_context_id"])
                await self.bind_visual_context_to_comment(
                    str(row["profile_id"]),
                    external_comment_id,
                    visual_context_id,
                    now=now,
                )
                result["visual_context_id"] = visual_context_id
            except Exception as exc:
                # Sending has already been durably confirmed. Visual context is
                # optional metadata and must never roll back or misclassify a
                # successful Xiaoheihe comment.
                result["visual_context_error"] = redact_text(str(exc))[:1000]
                result["visual_context_exception_type"] = type(exc).__name__
        return result

    async def bind_visual_context_to_comment(
        self,
        profile_id: str,
        external_comment_id: str,
        visual_context_id: int,
        *,
        now: float | None = None,
    ) -> None:
        if not external_comment_id:
            return
        current = float(now if now is not None else time.time())
        await self.db.execute(
            """
            INSERT INTO visual_context_comment_links(
                profile_id, external_comment_id, visual_context_id, created_at
            ) VALUES (?, ?, ?, ?)
            ON CONFLICT(profile_id, external_comment_id) DO UPDATE SET
                visual_context_id = excluded.visual_context_id,
                created_at = excluded.created_at
            """,
            (profile_id, external_comment_id, visual_context_id, current),
        )

    async def recent_outgoing_match(
        self,
        profile_id: str,
        route: RoutingTarget,
        content: str,
        *,
        since: float,
    ) -> dict[str, Any] | None:
        row = await self.db.fetchone(
            """
            SELECT * FROM outgoing_replies
            WHERE profile_id = ? AND post_id = ? AND root_comment_id = ?
              AND content_hash = ? AND attempted_at >= ?
            ORDER BY attempted_at DESC LIMIT 1
            """,
            (
                profile_id,
                route.post_id,
                route.root_comment_id,
                _content_hash(content),
                since,
            ),
        )
        return dict(row) if row else None

    async def has_replied_to_post(self, profile_id: str, post_id: str) -> bool:
        row = await self.db.fetchone(
            """
            SELECT 1 FROM outgoing_replies
            WHERE profile_id = ? AND post_id = ? AND status = 'sent'
            LIMIT 1
            """,
            (profile_id, post_id),
        )
        if row is not None:
            return True
        row = await self.db.fetchone(
            """
            SELECT 1 FROM self_comment_ids
            WHERE profile_id = ? AND post_id = ?
            LIMIT 1
            """,
            (profile_id, post_id),
        )
        return row is not None

    async def record_session(self, route: RoutingTarget) -> None:
        await self.db.execute(
            """
            INSERT INTO session_mappings(
                profile_id, session_id, post_id, root_comment_id, last_used_at
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(profile_id, session_id) DO UPDATE SET
                post_id = excluded.post_id,
                root_comment_id = excluded.root_comment_id,
                last_used_at = excluded.last_used_at
            """,
            (
                route.profile_id,
                route.session_id,
                route.post_id,
                route.root_comment_id,
                time.time(),
            ),
        )

    async def update_account_state(
        self, profile_id: str, **fields: str | int | float | None
    ) -> None:
        allowed = {
            "status",
            "uid",
            "nickname",
            "login_at",
            "last_login_check_at",
            "last_poll_at",
            "last_success_request_at",
            "last_error",
            "consecutive_401",
            "consecutive_403",
            "consecutive_429",
            "consecutive_poll_failures",
            "circuit_open_until",
        }
        safe_fields = {key: value for key, value in fields.items() if key in allowed}
        if "last_error" in safe_fields and safe_fields["last_error"] is not None:
            safe_fields["last_error"] = redact_text(str(safe_fields["last_error"]))[:2000]
        if not safe_fields:
            return
        keys = list(safe_fields)
        columns = ", ".join(f"{key} = ?" for key in keys)
        values = [safe_fields[key] for key in keys]
        async with self.db.transaction() as connection:
            await connection.execute(
                """
                INSERT OR IGNORE INTO account_state(profile_id, status)
                VALUES (?, 'idle')
                """,
                (profile_id,),
            )
            await connection.execute(
                f"UPDATE account_state SET {columns}, updated_at = CURRENT_TIMESTAMP "
                "WHERE profile_id = ?",
                (*values, profile_id),
            )

    async def account_state(self, profile_id: str) -> dict[str, Any]:
        row = await self.db.fetchone(
            "SELECT * FROM account_state WHERE profile_id = ?", (profile_id,)
        )
        return dict(row) if row else {"profile_id": profile_id, "status": "idle"}

    async def add_runtime_error(
        self,
        category: str,
        message: str,
        *,
        profile_id: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        await self.db.execute(
            """
            INSERT INTO runtime_errors(
                profile_id, category, message, details_json, created_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (
                profile_id,
                category,
                redact_text(message)[:2000],
                json.dumps(redact_data(details or {}), ensure_ascii=False),
                time.time(),
            ),
        )

    async def increment_counter(
        self, profile_id: str, *, reply: int = 0, proactive: int = 0, error: int = 0
    ) -> None:
        day = datetime.now(UTC).date().isoformat()
        await self.db.execute(
            """
            INSERT INTO daily_counters(
                profile_id, day, reply_count, proactive_count, error_count
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(profile_id, day) DO UPDATE SET
                reply_count = reply_count + excluded.reply_count,
                proactive_count = proactive_count + excluded.proactive_count,
                error_count = error_count + excluded.error_count
            """,
            (profile_id, day, reply, proactive, error),
        )

    async def reserve_proactive_request(self, profile_id: str, daily_limit: int) -> bool:
        """Atomically reserve one proactive AI-generation request for today."""
        day = datetime.now(UTC).date().isoformat()
        async with self.db.transaction() as connection:
            async with connection.execute(
                """
                SELECT proactive_count FROM daily_counters
                WHERE profile_id = ? AND day = ?
                """,
                (profile_id, day),
            ) as cursor:
                row = await cursor.fetchone()
            if row is not None and int(row["proactive_count"]) >= daily_limit:
                return False
            await connection.execute(
                """
                INSERT INTO daily_counters(
                    profile_id, day, reply_count, proactive_count, error_count
                ) VALUES (?, ?, 0, 1, 0)
                ON CONFLICT(profile_id, day) DO UPDATE SET
                    proactive_count = proactive_count + 1
                """,
                (profile_id, day),
            )
            return True

    async def today_counters(self, profile_id: str) -> dict[str, int]:
        day = datetime.now(UTC).date().isoformat()
        row = await self.db.fetchone(
            """
            SELECT reply_count, proactive_count, error_count
            FROM daily_counters WHERE profile_id = ? AND day = ?
            """,
            (profile_id, day),
        )
        return (
            {
                "reply_count": int(row["reply_count"]),
                "proactive_count": int(row["proactive_count"]),
                "error_count": int(row["error_count"]),
            }
            if row
            else {"reply_count": 0, "proactive_count": 0, "error_count": 0}
        )

    async def list_events(
        self,
        *,
        profile_id: str = "",
        status: str = "",
        uid: str = "",
        post_id: str = "",
        keyword: str = "",
        start_time: float | None = None,
        end_time: float | None = None,
        page: int = 1,
        page_size: int = 30,
    ) -> dict[str, Any]:
        where = ["1 = 1"]
        parameters: list[Any] = []
        if profile_id:
            where.append("profile_id = ?")
            parameters.append(profile_id)
        valid_status = {state.value for state in EventState}
        if status:
            if status not in valid_status:
                raise ValueError("无效事件状态")
            where.append("status = ?")
            parameters.append(status)
        if uid:
            where.append("sender_uid = ?")
            parameters.append(str(uid))
        if post_id:
            where.append("post_id = ?")
            parameters.append(str(post_id))
        if keyword:
            where.append("(content LIKE ? OR reply_text LIKE ?)")
            pattern = f"%{keyword[:100]}%"
            parameters.extend((pattern, pattern))
        if start_time is not None:
            where.append("COALESCE(completed_at, updated_at, discovered_at) >= ?")
            parameters.append(float(start_time))
        if end_time is not None:
            where.append("COALESCE(completed_at, updated_at, discovered_at) <= ?")
            parameters.append(float(end_time))
        safe_size = max(1, min(page_size, 100))
        safe_page = max(1, page)
        predicate = " AND ".join(where)
        count_row = await self.db.fetchone(
            f"SELECT COUNT(*) AS count FROM incoming_events WHERE {predicate}",
            parameters,
        )
        rows = await self.db.fetchall(
            f"""
            SELECT id, profile_id, external_event_id, external_comment_id,
                   notification_id, event_type, status, sender_uid,
                   sender_nickname, post_id, root_comment_id, parent_comment_id,
                   content, reply_text, error, should_filter, discovered_at,
                   updated_at, completed_at,
                   COALESCE(completed_at, updated_at, discovered_at) AS event_time,
                   generated_ms, retry_count, next_retry_at, delivery_mode, retry_reason,
                   (SELECT id FROM reply_runs WHERE event_id=incoming_events.id
                    ORDER BY id DESC LIMIT 1) AS last_run_id
            FROM incoming_events
            WHERE {predicate}
            ORDER BY COALESCE(completed_at, updated_at, discovered_at) DESC
            LIMIT ? OFFSET ?
            """,
            (*parameters, safe_size, (safe_page - 1) * safe_size),
        )
        items = [dict(row) for row in rows]
        run_ids = [item["last_run_id"] for item in items if item["last_run_id"]]
        runs = {}
        if run_ids:
            placeholders = ",".join("?" for _ in run_ids)
            runs = {
                row["id"]: dict(row)
                for row in await self.db.fetchall(
                    f"SELECT * FROM reply_runs WHERE id IN ({placeholders})", run_ids
                )
            }
        for item in items:
            item["metrics"] = runs.get(item.pop("last_run_id"))
            item["failure_category"] = failure_category(item["status"], item["error"])
        return {
            "items": items,
            "total": int(count_row["count"]) if count_row else 0,
            "page": safe_page,
            "page_size": safe_size,
        }

    async def queue_draft(self, event_id: int, profile_id: str, updated_at: float) -> bool:
        now = time.time()
        cursor = await self.db.execute(
            """UPDATE incoming_events
            SET delivery_mode='draft',status='retry_wait',next_retry_at=?,updated_at=?,
                completed_at=NULL,error='',retry_count=0
            WHERE id=? AND profile_id=? AND updated_at=? AND content IS NOT NULL
              AND status IN ('draft','dry_run','dead_letter')
              AND NOT EXISTS (
                SELECT 1 FROM outgoing_replies o WHERE o.incoming_event_id=incoming_events.id
                  AND o.status IN ('sending','send_unknown','sent'))
              AND NOT EXISTS (
                SELECT 1 FROM feed_candidates f WHERE f.incoming_event_id=incoming_events.id
                AND f.status IN ('pending','sending','send_unknown','sent'))""",
            (now, now, event_id, profile_id, updated_at),
        )
        return cursor.rowcount == 1

    async def expire_candidates(self, cutoff: float) -> int:
        changed = await self.db.execute(
            """UPDATE feed_candidates SET status='expired',reviewed_at=?
               WHERE status='pending' AND created_at<?""",
            (time.time(), cutoff),
        )
        return max(0, changed.rowcount)

    async def create_feed_candidate(
        self,
        profile_id: str,
        post_id: str,
        title: str,
        author_uid: str,
        text: str,
        reason: str,
        incoming_event_id: int | None = None,
        account_uid: str = "",
        simulation_only: bool = False,
        generated_ms: int | None = None,
    ) -> int | None:
        now = time.time()
        # Commit the candidate together with its reviewable parent. A cancellation
        # between two independent commits could otherwise leave a dispatched event.
        async with self.db.transaction() as connection:
            cursor = await connection.execute(
                """
                INSERT OR IGNORE INTO feed_candidates(
                    profile_id, post_id, post_title, post_author_uid,
                    generated_text, reason, incoming_event_id, created_at, account_uid,
                    simulation_only
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    profile_id,
                    post_id,
                    title,
                    str(author_uid),
                    text,
                    reason,
                    incoming_event_id,
                    now,
                    account_uid,
                    int(simulation_only),
                ),
            )
            if cursor.rowcount != 1:
                return None
            if incoming_event_id is not None:
                parent = await connection.execute(
                    """UPDATE incoming_events
                       SET status='generated',reply_text=?,reply_hash=?,error='',
                           generated_ms=COALESCE(?,generated_ms),next_retry_at=NULL,updated_at=?
                       WHERE id=? AND profile_id=? AND post_id=?
                         AND status IN ('claimed','context_ready','dispatched','generated')""",
                    (
                        text,
                        _content_hash(text),
                        generated_ms,
                        now,
                        incoming_event_id,
                        profile_id,
                        post_id,
                    ),
                )
                if parent.rowcount != 1:
                    raise ValueError("关联事件状态或目标已变化，未创建候选")
            return int(cursor.lastrowid)

    async def proactive_event_id(self, profile_id: str, post_id: str) -> int | None:
        row = await self.db.fetchone(
            """
            SELECT id FROM incoming_events
            WHERE profile_id = ? AND post_id = ? AND event_type = 'proactive_feed'
            ORDER BY id DESC
            LIMIT 1
            """,
            (profile_id, post_id),
        )
        return int(row["id"]) if row else None

    async def list_feed_candidates(
        self, *, status: str = "pending", limit: int = 100
    ) -> list[dict[str, Any]]:
        allowed = {
            "pending",
            "approved",
            "sending",
            "rejected",
            "sent",
            "expired",
            "failed",
            "send_unknown",
        }
        if status not in allowed:
            raise ValueError("无效候选状态")
        rows = await self.db.fetchall(
            """
            SELECT * FROM feed_candidates
            WHERE status = ?
            ORDER BY created_at DESC LIMIT ?
            """,
            (status, max(1, min(limit, 500))),
        )
        return [dict(row) for row in rows]

    async def feed_candidate(self, candidate_id: int) -> dict[str, Any] | None:
        row = await self.db.fetchone("SELECT * FROM feed_candidates WHERE id = ?", (candidate_id,))
        return dict(row) if row else None

    async def review_feed_candidate(
        self, candidate_id: int, status: str, edited_text: str | None = None
    ) -> bool:
        if status not in {
            "approved",
            "rejected",
            "sent",
            "failed",
            "expired",
            "send_unknown",
        }:
            raise ValueError("无效审核状态")
        cursor = await self.db.execute(
            """
            UPDATE feed_candidates
            SET status = ?, edited_text = COALESCE(?, edited_text), reviewed_at = ?
            WHERE id = ? AND status = 'pending'
            """,
            (status, edited_text, time.time(), candidate_id),
        )
        return cursor.rowcount == 1

    async def reject_feed_candidate(self, candidate_id: int) -> bool:
        cursor = await self.db.execute(
            """
            UPDATE feed_candidates
            SET status = 'rejected', reviewed_at = ?
            WHERE id = ? AND status IN ('pending', 'approved', 'send_unknown')
            """,
            (time.time(), candidate_id),
        )
        return cursor.rowcount == 1

    async def claim_feed_candidate_for_send(
        self,
        candidate_id: int,
        edited_text: str,
    ) -> dict[str, Any] | None:
        async with self.db.transaction() as connection:
            cursor = await connection.execute(
                """
                UPDATE feed_candidates
                SET status = 'sending', edited_text = ?, reviewed_at = ?
                WHERE id = ? AND status = 'pending' AND simulation_only = 0 AND retry_after <= ?
                """,
                (edited_text, time.time(), candidate_id, time.time()),
            )
            if cursor.rowcount != 1:
                return None
            result = await connection.execute(
                "SELECT * FROM feed_candidates WHERE id = ?",
                (candidate_id,),
            )
            row = await result.fetchone()
            return dict(row) if row is not None else None

    async def finish_feed_candidate_send(
        self,
        candidate_id: int,
        status: str,
        edited_text: str,
        *,
        sent_comment_id: str = "",
    ) -> bool:
        if status not in {"sent", "failed", "send_unknown"}:
            raise ValueError("无效候选发送终态")
        cursor = await self.db.execute(
            """
            UPDATE feed_candidates
            SET status = ?, edited_text = ?, reviewed_at = ?,
                sent_comment_id = CASE WHEN ? != '' THEN ? ELSE sent_comment_id END
            WHERE id = ? AND status = 'sending'
            """,
            (
                status,
                edited_text,
                time.time(),
                sent_comment_id,
                sent_comment_id,
                candidate_id,
            ),
        )
        return cursor.rowcount == 1

    async def recover_interrupted_feed_sends(self) -> int:
        cursor = await self.db.execute(
            """
            UPDATE feed_candidates
            SET status = 'send_unknown', reviewed_at = ?
            WHERE status = 'sending'
            """,
            (time.time(),),
        )
        await self.db.execute(
            """UPDATE incoming_events SET status='send_unknown',next_retry_at=NULL,
                error='发送过程被中断，请只读核对评论',updated_at=?
            WHERE status IN ('dispatched','generated','retry_wait') AND (
                id IN (SELECT incoming_event_id FROM feed_candidates WHERE status='send_unknown')
                OR id IN (SELECT incoming_event_id FROM outgoing_replies
                           WHERE status IN ('sending','send_unknown'))
            )""",
            (time.time(),),
        )
        return max(0, cursor.rowcount)

    async def cleanup_preview(
        self, retention: dict[str, Any], *, now: float | None = None
    ) -> dict[str, int]:
        current = now if now is not None else time.time()
        rules = self._cleanup_rules(retention, current)
        counts: dict[str, int] = {}
        for name, sql, parameters in rules:
            row = await self.db.fetchone(f"SELECT COUNT(*) AS count FROM ({sql})", parameters)
            counts[name] = int(row["count"]) if row else 0
        return counts

    async def cleanup(
        self,
        retention: dict[str, Any],
        *,
        batch_size: int = 500,
        now: float | None = None,
    ) -> dict[str, int]:
        current = now if now is not None else time.time()
        safe_batch = max(1, min(batch_size, 500))
        removed: dict[str, int] = {}
        for name, select_sql, parameters in self._cleanup_rules(retention, current):
            total = 0
            for _ in range(MAX_CLEANUP_BATCHES_PER_RULE):
                cursor = await self.db.execute(
                    f"DELETE FROM {name} WHERE rowid IN (SELECT rowid FROM ({select_sql}) LIMIT ?)",
                    (*parameters, safe_batch),
                )
                changed = max(0, cursor.rowcount)
                total += changed
                if changed < safe_batch:
                    break
            removed[name] = total
        await self.db.checkpoint()
        await self.db.incremental_vacuum()
        return removed

    async def enforce_soft_limit(
        self,
        retention: dict[str, Any],
        *,
        batch_size: int = 500,
    ) -> dict[str, int]:
        soft_limit = int(retention["database_soft_limit_mb"]) * 1024 * 1024
        if self.database_size() <= soft_limit:
            return {}
        safe_batch = max(1, min(batch_size, 500))
        operations = (
            (
                "visual_contexts",
                """
                DELETE FROM visual_contexts
                WHERE id IN (
                    SELECT id FROM visual_contexts
                    ORDER BY expires_at ASC, id ASC LIMIT ?
                )
                """,
            ),
            (
                "rejected_feed_candidates",
                """
                DELETE FROM feed_candidates
                WHERE id IN (
                    SELECT id FROM feed_candidates
                    WHERE status IN ('rejected', 'expired')
                    ORDER BY created_at ASC LIMIT ?
                )
                """,
            ),
            (
                "dry_run_bodies",
                """
                UPDATE incoming_events SET content = NULL, raw_json = NULL
                WHERE id IN (
                    SELECT id FROM incoming_events
                    WHERE status IN ('dry_run','draft')
                      AND (content IS NOT NULL OR raw_json IS NOT NULL)
                    ORDER BY completed_at ASC LIMIT ?
                )
                """,
            ),
            (
                "historical_event_bodies",
                """
                UPDATE incoming_events SET content = NULL, raw_json = NULL
                WHERE id IN (
                    SELECT id FROM incoming_events
                    WHERE status IN ('sent', 'ignored', 'dead_letter')
                      AND (content IS NOT NULL OR raw_json IS NOT NULL)
                    ORDER BY completed_at ASC LIMIT ?
                )
                """,
            ),
            (
                "successful_reply_bodies",
                """
                UPDATE outgoing_replies SET content = NULL
                WHERE id IN (
                    SELECT id FROM outgoing_replies
                    WHERE status = 'sent' AND content IS NOT NULL
                    ORDER BY confirmed_at ASC LIMIT ?
                )
                """,
            ),
        )
        changed: dict[str, int] = {}
        for name, sql in operations:
            cursor = await self.db.execute(sql, (safe_batch,))
            changed[name] = max(0, cursor.rowcount)
        await self.db.checkpoint()
        await self.db.incremental_vacuum()
        return changed

    def _cleanup_rules(
        self, retention: dict[str, Any], now: float
    ) -> list[tuple[str, str, tuple[Any, ...]]]:
        day = 86400
        failure_cutoff = now - int(retention["failed_days"]) * day
        session_cutoff = now - int(retention["session_mapping_days"]) * day
        dedup_cutoff = now - int(retention["dedup_days"]) * day
        dedup_day = datetime.fromtimestamp(dedup_cutoff, UTC).date().isoformat()
        error_cutoff = now - 30 * day
        return [
            (
                "visual_contexts",
                "SELECT rowid FROM visual_contexts WHERE expires_at <= ?",
                (now,),
            ),
            (
                "reply_runs",
                "SELECT rowid FROM reply_runs WHERE started_at < ?",
                (now - 90 * day,),
            ),
            (
                "processed_event_keys",
                "SELECT rowid FROM processed_event_keys WHERE created_at < ?",
                (dedup_cutoff,),
            ),
            (
                "session_mappings",
                "SELECT rowid FROM session_mappings WHERE last_used_at < ?",
                (session_cutoff,),
            ),
            (
                "runtime_errors",
                "SELECT rowid FROM runtime_errors WHERE created_at < ?",
                (error_cutoff,),
            ),
            (
                "feed_candidates",
                """
                SELECT rowid FROM feed_candidates
                WHERE status IN ('sent', 'rejected', 'expired', 'failed','approved')
                  AND created_at < ?
                """,
                (dedup_cutoff,),
            ),
            (
                "outgoing_replies",
                """
                SELECT rowid FROM outgoing_replies
                WHERE (status IN ('failed','retry_wait') AND attempted_at < ?)
                   OR (status IN ('sent', 'dry_run') AND attempted_at < ?)
                """,
                (failure_cutoff, dedup_cutoff),
            ),
            (
                "incoming_events",
                """
                SELECT rowid FROM incoming_events
                WHERE (
                    (status = 'dead_letter' AND completed_at < ?)
                    OR (status IN ('sent', 'dry_run','draft', 'ignored') AND completed_at < ?)
                )
                  AND NOT EXISTS (
                      SELECT 1 FROM outgoing_replies
                      WHERE outgoing_replies.incoming_event_id = incoming_events.id
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM feed_candidates
                      WHERE feed_candidates.incoming_event_id = incoming_events.id
                  )
                """,
                (failure_cutoff, dedup_cutoff),
            ),
            (
                "self_comment_ids",
                "SELECT rowid FROM self_comment_ids WHERE created_at < ?",
                (dedup_cutoff,),
            ),
            (
                "daily_counters",
                "SELECT rowid FROM daily_counters WHERE day < ?",
                (dedup_day,),
            ),
        ]

    async def prune_event_bodies(
        self, retention: dict[str, Any], *, now: float | None = None
    ) -> int:
        current = now if now is not None else time.time()
        incoming_cutoff = current - int(retention["incoming_body_days"]) * 86400
        dry_run_cutoff = current - int(retention["dry_run_days"]) * 86400
        reply_cutoff = current - int(retention["success_reply_days"]) * 86400
        incoming_cursor = await self.db.execute(
            """
            UPDATE incoming_events
            SET content = NULL, raw_json = NULL
            WHERE completed_at < ? AND status IN ('sent', 'ignored')
              AND (content IS NOT NULL OR raw_json IS NOT NULL)
            """,
            (incoming_cutoff,),
        )
        dry_run_cursor = await self.db.execute(
            """
            UPDATE incoming_events
            SET content = NULL, raw_json = NULL
            WHERE completed_at < ? AND status IN ('dry_run','draft')
              AND (content IS NOT NULL OR raw_json IS NOT NULL)
            """,
            (dry_run_cutoff,),
        )
        copies = await self.db.execute(
            """UPDATE incoming_events SET reply_text=NULL
            WHERE reply_text IS NOT NULL AND (
                (status='sent' AND completed_at<?) OR
                (status IN ('dry_run','draft','ignored') AND completed_at<?))""",
            (reply_cutoff, dry_run_cutoff),
        )
        simulated = await self.db.execute(
            """UPDATE outgoing_replies SET content=NULL WHERE status='dry_run'
               AND attempted_at<? AND content IS NOT NULL""",
            (dry_run_cutoff,),
        )
        candidates = await self.db.execute(
            """UPDATE feed_candidates SET generated_text='', edited_text=NULL
            WHERE (generated_text!='' OR edited_text IS NOT NULL) AND (
               (status='sent' AND reviewed_at<?)
               OR (status IN ('approved','expired','rejected') AND reviewed_at<?)
               OR (status='failed' AND reviewed_at<?))""",
            (reply_cutoff, dry_run_cutoff, current - int(retention["failed_days"]) * 86400),
        )
        replies_cursor = await self.db.execute(
            """
            UPDATE outgoing_replies
            SET content = NULL
            WHERE confirmed_at < ? AND status = 'sent' AND content IS NOT NULL
            """,
            (reply_cutoff,),
        )
        return sum(
            max(0, cursor.rowcount)
            for cursor in (
                incoming_cursor,
                dry_run_cursor,
                replies_cursor,
                copies,
                simulated,
                candidates,
            )
        )

    async def table_counts(self) -> dict[str, int]:
        tables = (
            "incoming_events",
            "processed_event_keys",
            "outgoing_replies",
            "self_comment_ids",
            "session_mappings",
            "feed_candidates",
            "runtime_errors",
            "daily_counters",
            "notification_cursors",
            "notification_backfills",
            "visual_contexts",
            "visual_context_event_links",
            "visual_context_comment_links",
        )
        counts: dict[str, int] = {}
        for table in tables:
            row = await self.db.fetchone(f"SELECT COUNT(*) AS count FROM {table}")
            counts[table] = int(row["count"]) if row else 0
        return counts

    def database_size(self) -> int:
        paths = (
            self.db.path,
            Path(f"{self.db.path}-wal"),
            Path(f"{self.db.path}-shm"),
        )
        return sum(path.stat().st_size for path in paths if path.exists())

    async def diagnostic_snapshot(self) -> dict[str, Any]:
        states = await self.db.fetchall(
            """
            SELECT profile_id, status, uid, nickname, login_at, last_login_check_at,
                   last_poll_at, last_success_request_at, last_error,
                   consecutive_401, consecutive_403, consecutive_429,
                   consecutive_poll_failures, circuit_open_until, updated_at
            FROM account_state
            """
        )
        errors = await self.db.fetchall(
            """
            SELECT profile_id, category, message, created_at
            FROM runtime_errors ORDER BY created_at DESC LIMIT 50
            """
        )
        return {
            "schema_version": await self.db.schema_version(),
            "database_size": self.database_size(),
            "counts": await self.table_counts(),
            "account_states": [dict(row) for row in states],
            "recent_errors": [dict(row) for row in errors],
        }


def failure_category(status: str, error: str) -> str:
    if status == "send_unknown":
        return "发送待核对"
    if status == "ignored":
        return "已过滤"
    if status not in {"retry_wait", "dead_letter"}:
        return ""
    for label, words in (
        ("账号与权限", ("401", "403", "凭证", "账号", "登录", "策略")),
        ("限流", ("频率", "限流", "429")),
        ("队列积压", ("队列", "待处理事件")),
        ("生成超时", ("推理耗时", "截止时间")),
        ("发送失败", ("评论", "发送")),
        ("网络或接口", ("网络", "超时", "timeout", "接口", "响应", "http")),
        ("生成异常", ("回复", "模型", "astrbot")),
    ):
        if any(word in (error or "").lower() for word in words):
            return label
    return "其他"


def _content_hash(content: str | None) -> str:
    return hashlib.sha256((content or "").encode("utf-8")).hexdigest()
