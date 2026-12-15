from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiosqlite


@dataclass(frozen=True, slots=True)
class ExecuteResult:
    rowcount: int
    lastrowid: int | None


MIGRATIONS: tuple[tuple[int, str], ...] = (
    (
        1,
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS account_state (
            profile_id TEXT PRIMARY KEY,
            status TEXT NOT NULL DEFAULT 'idle',
            uid TEXT NOT NULL DEFAULT '',
            nickname TEXT NOT NULL DEFAULT '',
            login_at TEXT,
            last_login_check_at TEXT,
            last_poll_at TEXT,
            last_success_request_at TEXT,
            last_error TEXT NOT NULL DEFAULT '',
            consecutive_401 INTEGER NOT NULL DEFAULT 0,
            consecutive_403 INTEGER NOT NULL DEFAULT 0,
            consecutive_429 INTEGER NOT NULL DEFAULT 0,
            consecutive_poll_failures INTEGER NOT NULL DEFAULT 0,
            circuit_open_until REAL NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS incoming_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            profile_id TEXT NOT NULL,
            external_event_id TEXT NOT NULL,
            external_comment_id TEXT NOT NULL,
            notification_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            status TEXT NOT NULL,
            sender_uid TEXT NOT NULL,
            sender_nickname TEXT NOT NULL DEFAULT '',
            post_id TEXT NOT NULL,
            root_comment_id TEXT NOT NULL DEFAULT '',
            parent_comment_id TEXT NOT NULL DEFAULT '',
            content TEXT,
            raw_json TEXT,
            reply_text TEXT,
            reply_hash TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '',
            should_filter INTEGER NOT NULL DEFAULT 0,
            discovered_at REAL NOT NULL,
            claimed_at REAL,
            completed_at REAL,
            updated_at REAL NOT NULL,
            generated_ms INTEGER,
            UNIQUE(profile_id, external_event_id),
            UNIQUE(profile_id, external_comment_id)
        );

        CREATE TABLE IF NOT EXISTS processed_event_keys (
            profile_id TEXT NOT NULL,
            event_key TEXT NOT NULL,
            key_type TEXT NOT NULL,
            created_at REAL NOT NULL,
            PRIMARY KEY(profile_id, event_key, key_type)
        );

        CREATE TABLE IF NOT EXISTS outgoing_replies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            profile_id TEXT NOT NULL,
            incoming_event_id INTEGER,
            post_id TEXT NOT NULL,
            root_comment_id TEXT NOT NULL DEFAULT '',
            parent_comment_id TEXT NOT NULL DEFAULT '',
            external_comment_id TEXT NOT NULL DEFAULT '',
            content TEXT,
            content_hash TEXT NOT NULL,
            status TEXT NOT NULL,
            attempted_at REAL NOT NULL,
            confirmed_at REAL,
            error TEXT NOT NULL DEFAULT '',
            FOREIGN KEY(incoming_event_id) REFERENCES incoming_events(id)
        );

        CREATE TABLE IF NOT EXISTS self_comment_ids (
            profile_id TEXT NOT NULL,
            external_comment_id TEXT NOT NULL,
            post_id TEXT NOT NULL,
            root_comment_id TEXT NOT NULL DEFAULT '',
            content_hash TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            PRIMARY KEY(profile_id, external_comment_id)
        );

        CREATE TABLE IF NOT EXISTS session_mappings (
            profile_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            post_id TEXT NOT NULL,
            root_comment_id TEXT NOT NULL DEFAULT '',
            last_used_at REAL NOT NULL,
            PRIMARY KEY(profile_id, session_id)
        );

        CREATE TABLE IF NOT EXISTS feed_candidates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            profile_id TEXT NOT NULL,
            post_id TEXT NOT NULL,
            post_title TEXT NOT NULL DEFAULT '',
            post_author_uid TEXT NOT NULL DEFAULT '',
            generated_text TEXT NOT NULL,
            edited_text TEXT,
            reason TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            created_at REAL NOT NULL,
            reviewed_at REAL,
            sent_comment_id TEXT NOT NULL DEFAULT '',
            UNIQUE(profile_id, post_id)
        );

        CREATE TABLE IF NOT EXISTS runtime_errors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            profile_id TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL,
            message TEXT NOT NULL,
            details_json TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL,
            resolved_at REAL
        );

        CREATE TABLE IF NOT EXISTS daily_counters (
            profile_id TEXT NOT NULL,
            day TEXT NOT NULL,
            reply_count INTEGER NOT NULL DEFAULT 0,
            proactive_count INTEGER NOT NULL DEFAULT 0,
            error_count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(profile_id, day)
        );
        """,
    ),
    (
        2,
        """
        CREATE INDEX IF NOT EXISTS idx_incoming_status_updated
            ON incoming_events(status, updated_at);
        CREATE INDEX IF NOT EXISTS idx_incoming_profile_time
            ON incoming_events(profile_id, discovered_at DESC);
        CREATE INDEX IF NOT EXISTS idx_incoming_sender
            ON incoming_events(profile_id, sender_uid, discovered_at DESC);
        CREATE INDEX IF NOT EXISTS idx_incoming_post
            ON incoming_events(profile_id, post_id, discovered_at DESC);
        CREATE INDEX IF NOT EXISTS idx_processed_created
            ON processed_event_keys(created_at);
        CREATE INDEX IF NOT EXISTS idx_outgoing_status_time
            ON outgoing_replies(status, attempted_at);
        CREATE INDEX IF NOT EXISTS idx_outgoing_target_hash
            ON outgoing_replies(profile_id, post_id, root_comment_id, content_hash);
        CREATE INDEX IF NOT EXISTS idx_session_last_used
            ON session_mappings(last_used_at);
        CREATE INDEX IF NOT EXISTS idx_feed_status_time
            ON feed_candidates(status, created_at);
        CREATE INDEX IF NOT EXISTS idx_errors_created
            ON runtime_errors(created_at);
        """,
    ),
    (
        3,
        """
        ALTER TABLE incoming_events
            ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE incoming_events
            ADD COLUMN next_retry_at REAL;
        CREATE INDEX IF NOT EXISTS idx_incoming_retry
            ON incoming_events(status, next_retry_at, updated_at);
        """,
    ),
    (
        4,
        """
        CREATE TABLE IF NOT EXISTS notification_cursors (
            profile_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            last_event_id TEXT NOT NULL DEFAULT '',
            initialized_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY(profile_id, event_type)
        );
        CREATE INDEX IF NOT EXISTS idx_notification_cursors_updated
            ON notification_cursors(updated_at);
        CREATE INDEX IF NOT EXISTS idx_outgoing_event_time
            ON outgoing_replies(incoming_event_id, attempted_at DESC);
        """,
    ),
    (
        5,
        """
        ALTER TABLE feed_candidates
            ADD COLUMN incoming_event_id INTEGER;
        CREATE INDEX IF NOT EXISTS idx_feed_incoming_event
            ON feed_candidates(incoming_event_id);
        UPDATE feed_candidates
        SET incoming_event_id = (
            SELECT id FROM incoming_events
            WHERE incoming_events.profile_id = feed_candidates.profile_id
              AND incoming_events.post_id = feed_candidates.post_id
              AND incoming_events.event_type = 'proactive_feed'
            ORDER BY incoming_events.id DESC
            LIMIT 1
        )
        WHERE incoming_event_id IS NULL;
        UPDATE incoming_events
        SET discovered_at = claimed_at
        WHERE event_type = 'proactive_feed'
          AND claimed_at IS NOT NULL
          AND claimed_at > discovered_at;
        """,
    ),
    (
        6,
        """
        UPDATE daily_counters SET proactive_count = 0;
        """,
    ),
    (
        7,
        """
        CREATE TABLE IF NOT EXISTS notification_backfills (
            profile_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            boundary_event_id TEXT NOT NULL,
            next_offset INTEGER NOT NULL DEFAULT 0,
            started_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY(profile_id, event_type)
        );
        CREATE INDEX IF NOT EXISTS idx_notification_backfills_updated
            ON notification_backfills(updated_at);
        """,
    ),
    (
        8,
        """
        CREATE INDEX IF NOT EXISTS idx_self_comment_post
            ON self_comment_ids(profile_id, post_id);
        CREATE INDEX IF NOT EXISTS idx_self_comment_created
            ON self_comment_ids(created_at);
        CREATE INDEX IF NOT EXISTS idx_incoming_status_completed
            ON incoming_events(status, completed_at);
        CREATE INDEX IF NOT EXISTS idx_daily_counters_day
            ON daily_counters(day);
        """,
    ),
    (
        9,
        """
        CREATE TABLE IF NOT EXISTS visual_contexts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            profile_id TEXT NOT NULL,
            post_id TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'original_post',
            image_fingerprint TEXT NOT NULL,
            image_hosts_json TEXT NOT NULL DEFAULT '[]',
            image_count INTEGER NOT NULL DEFAULT 0,
            caption TEXT NOT NULL,
            caption_hash TEXT NOT NULL,
            provider_id TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS visual_context_event_links (
            incoming_event_id INTEGER PRIMARY KEY,
            visual_context_id INTEGER NOT NULL,
            created_at REAL NOT NULL,
            FOREIGN KEY(incoming_event_id) REFERENCES incoming_events(id)
                ON DELETE CASCADE,
            FOREIGN KEY(visual_context_id) REFERENCES visual_contexts(id)
                ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS visual_context_comment_links (
            profile_id TEXT NOT NULL,
            external_comment_id TEXT NOT NULL,
            visual_context_id INTEGER NOT NULL,
            created_at REAL NOT NULL,
            PRIMARY KEY(profile_id, external_comment_id),
            FOREIGN KEY(visual_context_id) REFERENCES visual_contexts(id)
                ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_visual_context_lookup
            ON visual_contexts(
                profile_id, post_id, source, image_fingerprint,
                expires_at DESC, id DESC
            );
        CREATE INDEX IF NOT EXISTS idx_visual_context_expiry
            ON visual_contexts(expires_at);
        CREATE INDEX IF NOT EXISTS idx_visual_event_context
            ON visual_context_event_links(visual_context_id);
        CREATE INDEX IF NOT EXISTS idx_visual_comment_context
            ON visual_context_comment_links(visual_context_id);
        """,
    ),
    (
        10,
        """
        ALTER TABLE visual_contexts
            ADD COLUMN owner_uid TEXT NOT NULL DEFAULT '';
        ALTER TABLE visual_contexts
            ADD COLUMN owner_nickname TEXT NOT NULL DEFAULT '';
        ALTER TABLE visual_contexts
            ADD COLUMN owner_role TEXT NOT NULL DEFAULT 'unknown';
        """,
    ),
    (
        11,
        """
        ALTER TABLE incoming_events ADD COLUMN retry_reason TEXT NOT NULL DEFAULT '';
        ALTER TABLE feed_candidates ADD COLUMN simulation_only INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE incoming_events ADD COLUMN delivery_mode TEXT NOT NULL DEFAULT '';
        ALTER TABLE incoming_events ADD COLUMN account_uid TEXT NOT NULL DEFAULT '';
        ALTER TABLE feed_candidates ADD COLUMN retry_after REAL NOT NULL DEFAULT 0;
        ALTER TABLE feed_candidates ADD COLUMN account_uid TEXT NOT NULL DEFAULT '';
        ALTER TABLE notification_backfills ADD COLUMN remaining INTEGER;
        ALTER TABLE notification_backfills ADD COLUMN anchor_id TEXT NOT NULL DEFAULT '';
        CREATE TABLE reply_runs (
            id INTEGER PRIMARY KEY,
            event_id INTEGER NOT NULL REFERENCES incoming_events(id) ON DELETE CASCADE,
            profile_id TEXT NOT NULL,
            started_at REAL NOT NULL,
            queue_ms INTEGER, read_ms INTEGER, compress_ms INTEGER,
            image_ms INTEGER, model_ms INTEGER, send_ms INTEGER, total_ms INTEGER,
            main_calls INTEGER NOT NULL, image_calls INTEGER NOT NULL,
            compress_calls INTEGER NOT NULL, image_hits INTEGER NOT NULL,
            usage_reports INTEGER NOT NULL, input_tokens INTEGER NOT NULL,
            output_tokens INTEGER NOT NULL, cached_tokens INTEGER NOT NULL
        );
        CREATE TRIGGER finish_review AFTER UPDATE OF status ON feed_candidates
        WHEN NEW.status IN ('rejected','expired','approved')
        BEGIN
            UPDATE incoming_events SET
                status=CASE WHEN NEW.status='approved' THEN 'dry_run' ELSE 'ignored' END,
                reply_text=CASE WHEN NEW.status='approved'
                    THEN COALESCE(NEW.edited_text, reply_text)
                    ELSE reply_text END,
                reply_hash=CASE WHEN NEW.status='approved' THEN '' ELSE reply_hash END,
                error='', completed_at=NEW.reviewed_at, updated_at=NEW.reviewed_at,
                next_retry_at=NULL
            WHERE id=NEW.incoming_event_id AND status='generated';
        END;
        CREATE INDEX idx_runs_time ON reply_runs(started_at,profile_id);
        CREATE INDEX idx_runs_event ON reply_runs(event_id,id);
        UPDATE incoming_events SET status='ignored', completed_at=updated_at
        WHERE status='generated' AND event_type='proactive_feed' AND EXISTS (
            SELECT 1 FROM feed_candidates f WHERE f.incoming_event_id=incoming_events.id
            AND f.status IN ('rejected','expired')
        );
        UPDATE incoming_events SET status='dry_run', completed_at=updated_at
        WHERE status='generated' AND EXISTS (
            SELECT 1 FROM feed_candidates f WHERE f.incoming_event_id=incoming_events.id
            AND f.status='approved'
        );
        UPDATE incoming_events SET status='dry_run', completed_at=updated_at, next_retry_at=NULL
        WHERE status='retry_wait' AND EXISTS (
            SELECT 1 FROM outgoing_replies o WHERE o.incoming_event_id=incoming_events.id
            AND o.status='dry_run'
        );
        """,
    ),
)

MIGRATION_MARKERS = {
    1: "INSERT INTO schema_migrations(version) VALUES (1);",
    2: "INSERT INTO schema_migrations(version) VALUES (2);",
    3: "INSERT INTO schema_migrations(version) VALUES (3);",
    4: "INSERT INTO schema_migrations(version) VALUES (4);",
    5: "INSERT INTO schema_migrations(version) VALUES (5);",
    6: "INSERT INTO schema_migrations(version) VALUES (6);",
    7: "INSERT INTO schema_migrations(version) VALUES (7);",
    8: "INSERT INTO schema_migrations(version) VALUES (8);",
    9: "INSERT INTO schema_migrations(version) VALUES (9);",
    10: "INSERT INTO schema_migrations(version) VALUES (10);",
    11: "INSERT INTO schema_migrations(version) VALUES (11);",
}


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._connection: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()
        self._closed = False

    @property
    def connection(self) -> aiosqlite.Connection:
        if self._connection is None:
            raise RuntimeError("数据库尚未打开")
        return self._connection

    async def open(self) -> None:
        if self._connection is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._connection = await aiosqlite.connect(self.path)
        self._connection.row_factory = aiosqlite.Row
        await self._connection.execute("PRAGMA journal_mode=WAL")
        await self._connection.execute("PRAGMA foreign_keys=ON")
        await self._connection.execute("PRAGMA busy_timeout=5000")
        await self._connection.execute("PRAGMA synchronous=NORMAL")
        await self._connection.execute("PRAGMA auto_vacuum=INCREMENTAL")
        await self._connection.commit()
        await self.migrate()

    async def migrate(self) -> None:
        connection = self.connection
        await connection.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        await connection.commit()
        cursor = await connection.execute(
            "SELECT COALESCE(MAX(version), 0) AS version FROM schema_migrations"
        )
        row = await cursor.fetchone()
        current = int(row["version"]) if row else 0
        for version, script in MIGRATIONS:
            if version <= current:
                continue
            async with self._write_lock:
                wrapped = "\n".join(
                    (
                        "BEGIN IMMEDIATE;",
                        script,
                        MIGRATION_MARKERS[version],
                        "COMMIT;",
                    )
                )
                try:
                    await connection.executescript(wrapped)
                except BaseException:
                    with suppress(aiosqlite.OperationalError):
                        await connection.execute("ROLLBACK")
                    raise

    async def schema_version(self) -> int:
        row = await self.fetchone(
            "SELECT COALESCE(MAX(version), 0) AS version FROM schema_migrations"
        )
        return int(row["version"]) if row else 0

    async def execute(self, sql: str, parameters: Iterable[Any] = ()) -> ExecuteResult:
        async with self._write_lock:
            cursor = await self.connection.execute(sql, tuple(parameters))
            try:
                await self.connection.commit()
                return ExecuteResult(
                    rowcount=cursor.rowcount,
                    lastrowid=cursor.lastrowid,
                )
            finally:
                await cursor.close()

    async def executemany(
        self,
        sql: str,
        parameters: Iterable[Iterable[Any]],
    ) -> ExecuteResult:
        async with self._write_lock:
            cursor = await self.connection.executemany(sql, [tuple(items) for items in parameters])
            try:
                await self.connection.commit()
                return ExecuteResult(
                    rowcount=cursor.rowcount,
                    lastrowid=cursor.lastrowid,
                )
            finally:
                await cursor.close()

    async def fetchone(self, sql: str, parameters: Iterable[Any] = ()) -> aiosqlite.Row | None:
        async with self.connection.execute(sql, tuple(parameters)) as cursor:
            return await cursor.fetchone()

    async def fetchall(self, sql: str, parameters: Iterable[Any] = ()) -> list[aiosqlite.Row]:
        async with self.connection.execute(sql, tuple(parameters)) as cursor:
            return list(await cursor.fetchall())

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        async with self._write_lock:
            connection = self.connection
            try:
                # SQLite may have started the transaction when the await is cancelled.
                await connection.execute("BEGIN IMMEDIATE")
                yield connection
                await connection.commit()
            except BaseException:
                await connection.rollback()
                raise

    async def checkpoint(self) -> None:
        async with self._write_lock:
            async with self.connection.execute("PRAGMA wal_checkpoint(PASSIVE)") as cursor:
                await cursor.fetchall()

    async def incremental_vacuum(self, pages: int = 200) -> None:
        safe_pages = max(1, min(int(pages), 5000))
        async with self._write_lock:
            async with self.connection.execute(
                f"PRAGMA incremental_vacuum({safe_pages})"
            ) as cursor:
                await cursor.fetchall()
            await self.connection.commit()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        connection = self._connection
        self._connection = None
        if connection is not None:
            await connection.close()
