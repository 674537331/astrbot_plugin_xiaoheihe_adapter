from __future__ import annotations

import aiosqlite

from xiaoheihe.database import MIGRATIONS, Database


async def test_database_migrations_and_pragmas(tmp_path) -> None:
    database = Database(tmp_path / "adapter.db")
    await database.open()
    assert await database.schema_version() == MIGRATIONS[-1][0]
    mode = await database.fetchone("PRAGMA journal_mode")
    foreign_keys = await database.fetchone("PRAGMA foreign_keys")
    assert str(mode[0]).lower() == "wal"
    assert foreign_keys[0] == 1
    tables = await database.fetchall("SELECT name FROM sqlite_master WHERE type = 'table'")
    names = {row["name"] for row in tables}
    assert {
        "account_state",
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
    } <= names
    self_indexes = await database.fetchall("PRAGMA index_list(self_comment_ids)")
    assert {"idx_self_comment_post", "idx_self_comment_created"} <= {
        row["name"] for row in self_indexes
    }
    visual_indexes = await database.fetchall("PRAGMA index_list(visual_contexts)")
    assert {"idx_visual_context_lookup", "idx_visual_context_expiry"} <= {
        row["name"] for row in visual_indexes
    }
    visual_columns = await database.fetchall("PRAGMA table_info(visual_contexts)")
    assert {"owner_uid", "owner_nickname", "owner_role"} <= {row["name"] for row in visual_columns}
    lookup_columns = await database.fetchall("PRAGMA index_info(idx_visual_context_lookup)")
    assert [row["name"] for row in lookup_columns] == [
        "profile_id",
        "post_id",
        "source",
        "image_fingerprint",
        "expires_at",
        "id",
    ]
    plan = await database.fetchall(
        """
        EXPLAIN QUERY PLAN
        SELECT * FROM visual_contexts
        WHERE profile_id = ? AND post_id = ? AND source = 'original_post'
          AND image_fingerprint = ? AND expires_at > ?
        ORDER BY expires_at DESC, id DESC
        LIMIT 1
        """,
        ("default", "post", "fingerprint", 0),
    )
    details = [str(row["detail"]) for row in plan]
    assert any("idx_visual_context_lookup" in detail for detail in details)
    assert not any("TEMP B-TREE" in detail for detail in details)
    await database.close()


async def test_database_close_is_idempotent(tmp_path) -> None:
    database = Database(tmp_path / "adapter.db")
    await database.open()
    await database.close()
    await database.close()


async def test_database_upgrades_v2_to_latest(tmp_path) -> None:
    path = tmp_path / "upgrade.db"
    connection = await aiosqlite.connect(path)
    await connection.executescript(MIGRATIONS[0][1])
    await connection.executescript(MIGRATIONS[1][1])
    await connection.execute("INSERT INTO schema_migrations(version) VALUES (1), (2)")
    await connection.execute(
        """
        INSERT INTO daily_counters(profile_id, day, proactive_count)
        VALUES ('default', '2026-08-01', 20)
        """
    )
    await connection.commit()
    await connection.close()

    database = Database(path)
    await database.open()
    assert await database.schema_version() == MIGRATIONS[-1][0]
    columns = await database.fetchall("PRAGMA table_info(incoming_events)")
    names = {row["name"] for row in columns}
    assert {"retry_count", "next_retry_at"} <= names
    tables = await database.fetchall("SELECT name FROM sqlite_master WHERE type = 'table'")
    assert "notification_cursors" in {row["name"] for row in tables}
    assert "notification_backfills" in {row["name"] for row in tables}
    counter = await database.fetchone(
        "SELECT proactive_count FROM daily_counters WHERE profile_id = 'default'"
    )
    assert counter["proactive_count"] == 0
    await database.close()


async def test_database_upgrades_v9_visual_records_with_unknown_owner(tmp_path) -> None:
    path = tmp_path / "upgrade-v9.db"
    connection = await aiosqlite.connect(path)
    for _version, script in MIGRATIONS[:9]:
        await connection.executescript(script)
    await connection.executemany(
        "INSERT INTO schema_migrations(version) VALUES (?)",
        [(version,) for version, _script in MIGRATIONS[:9]],
    )
    await connection.execute(
        """
        INSERT INTO visual_contexts(
            profile_id, post_id, source, image_fingerprint,
            image_hosts_json, image_count, caption, caption_hash,
            provider_id, model, created_at, expires_at
        ) VALUES ('default', 'post-old', 'original_post', 'fingerprint-old',
                  '[]', 1, '旧版图片描述', 'hash-old',
                  'vision', 'model', 1, 9999999999)
        """
    )
    await connection.commit()
    await connection.close()

    database = Database(path)
    await database.open()
    assert await database.schema_version() == MIGRATIONS[-1][0]
    record = await database.fetchone(
        "SELECT owner_uid, owner_nickname, owner_role FROM visual_contexts WHERE post_id = ?",
        ("post-old",),
    )
    assert dict(record) == {
        "owner_uid": "",
        "owner_nickname": "",
        "owner_role": "unknown",
    }
    await database.close()


async def test_v10_migration_preserves_active_data_and_stops_old_simulations(tmp_path):
    path = tmp_path / "upgrade-v10.db"
    async with aiosqlite.connect(path) as db:
        for version, script in MIGRATIONS[:10]:
            await db.executescript(script)
            await db.execute("INSERT INTO schema_migrations(version) VALUES (?)", (version,))
        await db.executemany(
            """INSERT INTO incoming_events(id, profile_id, external_event_id,
            external_comment_id, notification_id, event_type, status, sender_uid,
            post_id, discovered_at, updated_at, content, reply_text)
            VALUES (?, 'default', ?, ?, 'n', ?, ?, 'sender', ?, 1, 2, '原文', '初稿')""",
            [
                (1, "1", "a", "reply", "retry_wait", "1"),
                (2, "2", "b", "proactive_feed", "generated", "2"),
                (3, "3", "c", "proactive_feed", "generated", "3"),
                (4, "4", "d", "proactive_feed", "generated", "4"),
                (5, "5", "e", "proactive_feed", "retry_wait", "5"),
            ],
        )
        await db.execute(
            """INSERT INTO outgoing_replies(profile_id, incoming_event_id, post_id,
            content_hash, status, attempted_at)
            VALUES ('default', 1, '1', 'hash','dry_run',2)"""
        )
        await db.executemany(
            """INSERT INTO feed_candidates(profile_id,post_id,generated_text,edited_text,
               created_at,status,incoming_event_id)
               VALUES ('default',?,'原始候选','人工改稿',1,?,?)""",
            [("2", "rejected", 2), ("3", "approved", 3), ("4", "pending", 4)],
        )
        await db.execute(
            """INSERT INTO account_state(profile_id,uid,status)
               VALUES ('default','990','success')"""
        )
        await db.commit()
    for _ in range(2):
        database = Database(path)
        await database.open()
        try:
            assert await database.schema_version() == 11
            rows = await database.fetchall("SELECT * FROM incoming_events ORDER BY id")
            assert [r["status"] for r in rows] == [
                "dry_run",
                "ignored",
                "dry_run",
                "generated",
                "retry_wait",
            ]
            assert rows[4]["delivery_mode"] == ""
            assert all(r["content"] == "原文" for r in rows)
            pending = await database.fetchone(
                "SELECT * FROM feed_candidates WHERE status='pending'"
            )
            assert pending["edited_text"] == "人工改稿"
            assert (await database.fetchone("SELECT * FROM account_state"))["uid"] == "990"
            assert not await database.fetchall("PRAGMA foreign_key_check")
            assert (await database.fetchone("PRAGMA integrity_check"))[0] == "ok"
        finally:
            await database.close()
