from __future__ import annotations

import asyncio
import time

import pytest

from xiaoheihe import __version__
from xiaoheihe.api_client import SendUncertainError, XiaoheiheApiError
from xiaoheihe.models import (
    Credentials,
    EventState,
    Notification,
    NotificationType,
    RoutingTarget,
    SendResult,
)
from xiaoheihe.runtime import RuntimeServices, bind_runtime, get_runtime, unbind_runtime


def notification() -> Notification:
    return Notification(
        profile_id="default",
        external_event_id="runtime-event",
        external_comment_id="runtime-comment",
        notification_id="runtime-notice",
        event_type=NotificationType.MENTION,
        sender_uid="user",
        sender_nickname="User",
        post_id="post",
        root_comment_id="root",
        parent_comment_id="root",
        content="hello",
        created_at=time.time(),
    )


async def test_runtime_dry_run_delivery_and_idempotent_close(tmp_path, fake_config) -> None:
    runtime = RuntimeServices(fake_config, tmp_path)
    await runtime.ensure_started()
    event_id = await runtime.repository.claim_event(notification())
    result = await runtime.deliver(
        event_id=event_id,
        route=RoutingTarget("default", "post", "root", "root"),
        content="dry reply",
        dry_run=True,
    )
    assert result["status"] == "dry_run"
    row = await runtime.repository.db.fetchone(
        "SELECT status, reply_text FROM incoming_events WHERE id = ?", (event_id,)
    )
    assert row["status"] == EventState.DRY_RUN.value
    assert row["reply_text"] == "dry reply"
    await runtime.close()
    await runtime.close()


async def test_runtime_dry_run_can_remain_replayable(tmp_path, fake_config) -> None:
    fake_config["reply"]["dry_run_mark_processed"] = False
    runtime = RuntimeServices(fake_config, tmp_path)
    await runtime.ensure_started()
    event_id = await runtime.repository.claim_event(notification())
    await runtime.deliver(
        event_id=event_id,
        route=RoutingTarget("default", "post", "root", "root"),
        content="dry reply",
        dry_run=True,
    )
    row = await runtime.repository.db.fetchone(
        "SELECT status, next_retry_at FROM incoming_events WHERE id = ?",
        (event_id,),
    )
    assert row["status"] == EventState.DRAFT.value
    assert row["next_retry_at"] is None
    assert await runtime.repository.due_retry_events() == []
    await runtime.close()


async def test_runtime_status_has_no_credentials(tmp_path, fake_config) -> None:
    runtime = RuntimeServices(fake_config, tmp_path)
    runtime.set_configured_adapters(
        [
            {
                "id": "xiaoheihe-main",
                "profile_id": "default",
                "enable": True,
            }
        ]
    )
    status = await runtime.status()
    assert status["version"] == f"v{__version__}"
    assert status["profiles"][0]["has_credentials"] is False
    assert status["database_size"] >= 0
    assert status["adapters"] == [
        {
            "id": "xiaoheihe-main",
            "profile_id": "default",
            "enabled": True,
            "running": False,
        }
    ]
    await runtime.close()


async def test_runtime_update_reopens_persistent_credentials_database_and_cursor(
    tmp_path,
    fake_config,
) -> None:
    first = RuntimeServices(fake_config, tmp_path)
    await first.ensure_started()
    first.credentials.save(
        Credentials(
            profile_id="default",
            uid="10001",
            nickname="Persisted",
            cookies={"pkey": "fixture"},
            device_id="a" * 32,
        )
    )
    event_id = await first.repository.claim_event(notification())
    await first.repository.mark_event(
        event_id,
        EventState.DRY_RUN,
        reply_text="persisted result",
    )
    await first.repository.initialize_notification_cursor(
        "default",
        NotificationType.MENTION.value,
        "90001",
    )
    await first.close()

    second = RuntimeServices(fake_config, tmp_path)
    await second.ensure_started()
    stored = second.credentials.load("default")
    row = await second.repository.db.fetchone(
        "SELECT status, reply_text FROM incoming_events WHERE id = ?",
        (event_id,),
    )

    assert stored is not None
    assert stored.uid == "10001"
    assert dict(row) == {
        "status": EventState.DRY_RUN.value,
        "reply_text": "persisted result",
    }
    assert (
        await second.repository.notification_cursor(
            "default",
            NotificationType.MENTION.value,
        )
        == "90001"
    )
    await second.close()


async def test_cleanup_loop_recovers_after_transient_failure(
    tmp_path,
    fake_config,
    monkeypatch,
) -> None:
    runtime = RuntimeServices(fake_config, tmp_path)
    attempts = 0
    delays = []

    async def cleanup_once():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("database is locked")
        raise asyncio.CancelledError

    async def no_wait(delay):
        delays.append(delay)

    monkeypatch.setattr(runtime, "_run_cleanup_once", cleanup_once)
    monkeypatch.setattr(runtime, "_cleanup_sleep", no_wait)

    with pytest.raises(asyncio.CancelledError):
        await runtime._cleanup_loop()

    assert attempts == 2
    assert delays[:2] == [60, 3600]
    assert runtime.tasks.failures() == []
    assert "cleanup" in runtime._alerts
    await runtime.close()


async def test_runtime_auth_circuit_alert(tmp_path, fake_config) -> None:
    runtime = RuntimeServices(fake_config, tmp_path)
    await runtime.ensure_started()
    await runtime._on_auth_invalid("default", 401)
    state = await runtime.repository.account_state("default")
    assert state["status"] == "credential_invalid"
    assert state["circuit_open_until"] > time.time()
    assert (await runtime.status())["alerts"]
    await runtime.close()


async def test_runtime_reports_astrbot_segmented_reply(tmp_path, fake_config) -> None:
    runtime = RuntimeServices(fake_config, tmp_path)
    runtime.report_segmented_reply_aggregated("default")
    runtime.report_segmented_reply_aggregated("default")

    alerts = {item["key"]: item for item in (await runtime.status())["alerts"]}
    assert "astrbot_segmented_reply" in alerts
    assert "自动合并为一条评论" in alerts["astrbot_segmented_reply"]["message"]
    matching_logs = [
        entry for entry in runtime.logging.list() if "检测到 AstrBot 分段回复" in entry["message"]
    ]
    assert len(matching_logs) == 1
    await runtime.close()


async def test_auxiliary_provider_cooldown_is_visible_logged_once_and_manual_clearable(
    tmp_path,
    fake_config,
) -> None:
    runtime = RuntimeServices(fake_config, tmp_path)

    class ForbiddenError(RuntimeError):
        status_code = 403

    assert RuntimeServices._aux_provider_cooldown_seconds(RuntimeError("Error code: 403")) == 300

    first_error = ForbiddenError("403 forbidden")
    first_error.__cause__ = TimeoutError("upstream handshake timed out")
    runtime.report_auxiliary_provider_failure(
        "default",
        "image",
        "vision-fixed",
        first_error,
        details={"event_type": "reply", "image_count": 2},
    )
    runtime.report_auxiliary_provider_failure(
        "default",
        "image",
        "vision-fixed",
        ForbiddenError("403 forbidden again"),
    )

    assert runtime.auxiliary_provider_available("default", "image", "vision-fixed") is False
    status = await runtime.status()
    assert len(status["provider_cooldowns"]) == 1
    cooldown = status["provider_cooldowns"][0]
    assert cooldown["provider_id"] == "vision-fixed"
    assert cooldown["purpose"] == "image"
    assert 1 <= cooldown["remaining_seconds"] <= 300
    assert any("vision-fixed" in alert["message"] for alert in status["alerts"])
    matching_logs = [
        entry
        for entry in runtime.logging.list()
        if "辅助模型调用失败，已进入冷却" in entry["message"]
    ]
    assert len(matching_logs) == 1
    details = matching_logs[0]["details"]
    assert details["http_status_code"] == 403
    assert details["exception_type"] == "ForbiddenError"
    assert details["cause_exception_type"] == "TimeoutError"
    assert details["event_type"] == "reply"
    assert details["image_count"] == 2

    assert runtime.clear_auxiliary_provider_cooldown("default", "image", "vision-fixed") is True
    assert runtime.auxiliary_provider_available("default", "image", "vision-fixed") is True
    assert (await runtime.status())["provider_cooldowns"] == []
    assert any("WebUI 手动结束" in entry["message"] for entry in runtime.logging.list())
    await runtime.close()


async def test_runtime_persists_missing_web_client_identity(
    tmp_path,
    fake_config,
) -> None:
    runtime = RuntimeServices(fake_config, tmp_path)
    runtime.credentials.save(
        Credentials(
            profile_id="default",
            uid="10001",
            nickname="Bot",
            cookies={"pkey": "fixture"},
        )
    )

    await runtime.get_client("default")

    stored = runtime.credentials.load("default")
    assert stored is not None
    assert len(stored.device_id) == 32
    assert stored.cookies["x_xhh_tokenid"]
    await runtime.close()


async def test_profile_recovery_clears_auth_alert_and_preserves_qr_client(
    tmp_path,
    fake_config,
) -> None:
    runtime = RuntimeServices(fake_config, tmp_path)
    await runtime.ensure_started()
    await runtime._on_auth_invalid("default", 401)
    anonymous = await runtime.get_client("default", anonymous=True)
    await runtime.repository.update_account_state("default", status="waiting_scan")

    await runtime.notify_profile_changed("default", preserve_anonymous=True)

    assert anonymous.closed is False
    assert all(item["key"] != "default:401" for item in (await runtime.status())["alerts"])
    await runtime.close()


async def test_runtime_client_pool_and_binding(tmp_path, fake_config) -> None:
    runtime = RuntimeServices(fake_config, tmp_path)
    bind_runtime(runtime)
    assert get_runtime() is runtime
    first = await runtime.get_client("default", anonymous=True)
    second = await runtime.get_client("default", anonymous=True)
    assert first is second
    await runtime.invalidate_client("default")
    assert first.closed
    unbind_runtime(runtime)
    with pytest.raises(RuntimeError):
        get_runtime()
    await runtime.close()


async def test_runtime_client_pool_singleflights_concurrent_start(
    tmp_path,
    fake_config,
    monkeypatch,
) -> None:
    runtime = RuntimeServices(fake_config, tmp_path)
    load_calls = 0
    start_calls = 0

    def load_credentials(profile_id):
        nonlocal load_calls
        load_calls += 1
        assert profile_id == "default"
        return None

    class FakeClient:
        def __init__(self, profile_id, *, credentials=None, **kwargs) -> None:
            self.profile_id = profile_id
            self.credentials = credentials
            self.closed = False

        async def start(self) -> None:
            nonlocal start_calls
            start_calls += 1
            await asyncio.sleep(0)

        async def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(runtime.credentials, "load", load_credentials)
    monkeypatch.setattr("xiaoheihe.runtime.XiaoheiheApiClient", FakeClient)

    clients = await asyncio.gather(*(runtime.get_client("default") for _ in range(8)))

    assert len({id(client) for client in clients}) == 1
    assert load_calls == 1
    assert start_calls == 1
    await runtime.close()


class FakeSendingClient:
    def __init__(self, result=None, error=None) -> None:
        self.credentials = type("Cred", (), {"uid": "bot"})()
        self.result = result or SendResult("sent-1", True)
        self.error = error
        self.comments = []
        self.send_calls = 0

    async def send_comment(self, route, content, *, before_write):
        await before_write()
        self.send_calls += 1
        if self.error:
            raise self.error
        return self.result

    async def recent_comments(self, route, limit=20):
        return self.comments


async def test_runtime_real_delivery_confirms_self_comment(tmp_path, fake_config) -> None:
    fake_config["profiles"][0]["dry_run"] = False
    runtime = RuntimeServices(fake_config, tmp_path)
    await runtime.ensure_started()
    event_id = await runtime.repository.claim_event(notification())
    client = FakeSendingClient()

    async def get_client(profile_id, anonymous=False):
        return client

    runtime.get_client = get_client
    result = await runtime.deliver(
        event_id=event_id,
        route=RoutingTarget("default", "post", "root", "root"),
        content="real reply",
        dry_run=False,
    )
    assert result["external_comment_id"] == "sent-1"
    assert await runtime.repository.is_self_comment("default", "sent-1")
    await runtime.close()


async def test_runtime_send_unknown_never_blindly_retries(tmp_path, fake_config) -> None:
    fake_config["profiles"][0]["dry_run"] = False
    runtime = RuntimeServices(fake_config, tmp_path)
    await runtime.ensure_started()
    event_id = await runtime.repository.claim_event(notification())
    client = FakeSendingClient(error=SendUncertainError("unknown", category="send_unknown"))

    async def get_client(profile_id, anonymous=False):
        return client

    runtime.get_client = get_client
    with pytest.raises(SendUncertainError):
        await runtime.deliver(
            event_id=event_id,
            route=RoutingTarget("default", "post", "root", "root"),
            content="maybe sent",
            dry_run=False,
        )
    row = await runtime.repository.db.fetchone(
        "SELECT status FROM incoming_events WHERE id = ?", (event_id,)
    )
    assert row["status"] == "send_unknown"
    outgoing = await runtime.repository.db.fetchone(
        "SELECT status FROM outgoing_replies WHERE incoming_event_id = ?", (event_id,)
    )
    assert outgoing["status"] == "send_unknown"
    await runtime.close()


@pytest.mark.parametrize("category", ["upstream_rejected", "write_contract"])
async def test_runtime_upstream_failed_is_terminal_and_never_resent(
    tmp_path,
    fake_config,
    category,
) -> None:
    fake_config["profiles"][0]["dry_run"] = False
    runtime = RuntimeServices(fake_config, tmp_path)
    await runtime.ensure_started()
    event_id = await runtime.repository.claim_event(notification())
    client = FakeSendingClient(
        error=XiaoheiheApiError(
            "小黑盒 API 返回非成功状态 failed: code 1000",
            category=category,
        )
    )

    async def get_client(profile_id, anonymous=False):
        return client

    runtime.get_client = get_client
    route = RoutingTarget("default", "post", "root", "root")
    with pytest.raises(XiaoheiheApiError, match="code 1000"):
        await runtime.deliver(
            event_id=event_id,
            route=route,
            content="must send once",
            dry_run=False,
        )
    row = await runtime.repository.db.fetchone(
        "SELECT status FROM incoming_events WHERE id = ?",
        (event_id,),
    )
    assert row["status"] == EventState.DEAD_LETTER.value

    with pytest.raises(XiaoheiheApiError, match="阻止再次发送"):
        await runtime.deliver(
            event_id=event_id,
            route=route,
            content="must send once",
            dry_run=False,
        )
    assert client.send_calls == 1
    outgoing_count = await runtime.repository.db.fetchone(
        "SELECT COUNT(*) AS count FROM outgoing_replies WHERE incoming_event_id = ?",
        (event_id,),
    )
    assert outgoing_count["count"] == 1
    await runtime.close()


@pytest.mark.parametrize("category", ["server", "http", "response_shape"])
async def test_runtime_ambiguous_response_blocks_second_post(
    tmp_path, fake_config, category
) -> None:
    fake_config["profiles"][0]["dry_run"] = False
    runtime = RuntimeServices(fake_config, tmp_path)
    await runtime.ensure_started()
    event_id = await runtime.repository.claim_event(notification())
    client = FakeSendingClient(error=XiaoheiheApiError("uncertain fixture", category=category))

    async def get_client(profile_id, anonymous=False):
        return client

    runtime.get_client = get_client
    route = RoutingTarget("default", "post", "root", "root")
    try:
        for _ in range(2):
            with pytest.raises(SendUncertainError):
                await runtime.deliver(
                    event_id=event_id, route=route, content="maybe sent", dry_run=False
                )
        assert client.send_calls == 1
        outgoing = await runtime.repository.latest_outgoing_for_event(event_id)
        assert outgoing["status"] == "send_unknown"
        assert await runtime.repository.due_retry_events(profile_id="default") == []
    finally:
        await runtime.close()


@pytest.mark.parametrize(
    ("root_id", "parent_id", "wire_route"),
    [
        ("root", "root", {"link_id": "post", "root_id": "root", "reply_id": "root"}),
        ("", "", {"post_id": "post", "root_id": -1, "reply_id": 0}),
        (
            "root",
            "root",
            {"link": {"linkid": "post"}, "root_comment_id": "root", "parent_comment_id": "root"},
        ),
    ],
)
async def test_runtime_timeout_is_confirmed_only_by_recent_matching_comment(
    tmp_path, fake_config, root_id, parent_id, wire_route
) -> None:
    fake_config["profiles"][0]["dry_run"] = False
    runtime = RuntimeServices(fake_config, tmp_path)
    await runtime.ensure_started()
    event_id = await runtime.repository.claim_event(notification())
    client = FakeSendingClient(error=SendUncertainError("unknown", category="send_unknown"))
    client.comments = [
        {
            "commentid": "confirmed-after-timeout",
            **wire_route,
            "content": "maybe sent",
            "created_at": time.time(),
            "user": {"uid": "bot"},
        }
    ]

    async def get_client(profile_id, anonymous=False):
        return client

    runtime.get_client = get_client
    result = await runtime.deliver(
        event_id=event_id,
        route=RoutingTarget("default", "post", root_id, parent_id),
        content="maybe sent",
        dry_run=False,
    )
    assert result["confirmed_after_timeout"] is True
    assert result["external_comment_id"] == "confirmed-after-timeout"
    row = await runtime.repository.db.fetchone(
        "SELECT status FROM incoming_events WHERE id = ?", (event_id,)
    )
    assert row["status"] == EventState.SENT.value
    assert await runtime.repository.is_self_comment("default", "confirmed-after-timeout")
    await runtime.close()


@pytest.mark.parametrize(
    "overrides",
    [
        {"link_id": "other-post"},
        {"root_id": "other-root"},
        {"reply_id": "other-parent"},
        {"link_id": None},
        {"root_id": None},
        {"reply_id": None},
        {"post_id": "conflicting-post"},
        {"created_at": -60},
    ],
)
async def test_runtime_never_confirms_comment_with_wrong_or_missing_target(
    tmp_path, fake_config, overrides
) -> None:
    fake_config["profiles"][0]["dry_run"] = False
    runtime = RuntimeServices(fake_config, tmp_path)
    await runtime.ensure_started()
    event_id = await runtime.repository.claim_event(notification())
    client = FakeSendingClient(error=SendUncertainError("unknown", category="send_unknown"))
    comment = {
        "commentid": "unrelated-comment",
        "link_id": "post",
        "root_id": "root",
        "reply_id": "root",
        "content": "maybe sent",
        "created_at": time.time(),
        "user": {"uid": "bot"},
        **overrides,
    }
    if overrides.get("created_at") == -60:
        comment["created_at"] = time.time() - 60
    client.comments = [comment]

    async def get_client(profile_id, anonymous=False):
        return client

    runtime.get_client = get_client
    try:
        for _ in range(2):
            with pytest.raises(SendUncertainError):
                await runtime.deliver(
                    event_id=event_id,
                    route=RoutingTarget("default", "post", "root", "root"),
                    content="maybe sent",
                    dry_run=False,
                )
        assert client.send_calls == 1
        assert not await runtime.repository.is_self_comment("default", "unrelated-comment")
        outgoing = await runtime.repository.latest_outgoing_for_event(event_id)
        assert outgoing["status"] == "send_unknown"
    finally:
        await runtime.close()


async def test_runtime_capture_candidate_and_floor_lock_bound(tmp_path, fake_config) -> None:
    runtime = RuntimeServices(fake_config, tmp_path)
    await runtime.ensure_started()
    event_id = await runtime.repository.claim_event(notification())
    candidate_id = await runtime.capture_feed_candidate(
        event_id=event_id,
        route=RoutingTarget("default", "post"),
        content="candidate",
        metadata={
            "post_title": "Title",
            "post_author_uid": "author",
            "candidate_reason": "reason",
        },
    )
    assert candidate_id
    assert runtime._floor_lock(RoutingTarget("default", "post")) is (
        runtime._floor_lock(RoutingTarget("default", "post"))
    )
    await runtime._on_auth_invalid("default", 403)
    assert (await runtime.repository.account_state("default"))["consecutive_403"] == 1
    await runtime.close()


async def test_runtime_logs_visual_binding_failure_without_reclassifying_send(
    tmp_path,
    fake_config,
) -> None:
    runtime = RuntimeServices(fake_config, tmp_path)
    runtime._log_visual_context_binding(
        42,
        "confirmed-comment",
        {
            "profile_id": "default",
            "incoming_event_id": 7,
            "visual_context_id": None,
            "visual_context_error": "database is full",
            "visual_context_exception_type": "OperationalError",
        },
    )

    entry = runtime.logging.list(limit=1)[0]
    assert entry["level"] == "ERROR"
    assert entry["details"]["send_confirmation_preserved"] is True
    assert entry["details"]["external_comment_id"] == "confirmed-comment"
    await runtime.close()


async def test_runtime_provider_route_warning_is_visible_and_clearable(
    tmp_path,
    fake_config,
) -> None:
    runtime = RuntimeServices(fake_config, tmp_path)

    runtime.set_provider_route_warning("default", "把 AstrBot 主模型放到第一回退")
    status = await runtime.status()
    assert any(
        alert["key"] == "default:provider_route" and alert["level"] == "warning"
        for alert in status["alerts"]
    )

    runtime.set_provider_route_warning("default", "")
    status = await runtime.status()
    assert all(alert["key"] != "default:provider_route" for alert in status["alerts"])
    assert any(
        entry["message"] == "Provider 路由配置警告已解除"
        for entry in runtime.logging.list(limit=10)
    )
    await runtime.close()
