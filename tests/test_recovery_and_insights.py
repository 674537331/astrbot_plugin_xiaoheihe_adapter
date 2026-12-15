"""Exercise the real SQLite, worker, adapter, approval and delivery paths offline."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from tests.astrbot_stubs import REQUEST, MessageChain, Plain, Query
from tests.test_notification_service import make_service, notice
from xiaoheihe.adapter import XiaoheihePlatformAdapter
from xiaoheihe.api_client import RateLimitedError, SendUncertainError, XiaoheiheApiError
from xiaoheihe.context_builder import ContextBuilder
from xiaoheihe.metrics import ImageCalls, ReplyMetrics, usage_by_day
from xiaoheihe.models import (
    ApiPage,
    Credentials,
    EventState,
    NotificationType,
    SendResult,
    ThreadContext,
)
from xiaoheihe.notification_service import _notification_from_row
from xiaoheihe.runtime import RuntimeServices, bind_runtime, unbind_runtime
from xiaoheihe.web_api import WebApiController


class Server:
    def __init__(self):
        self.credentials = Credentials("default", "bot", "小黑盒", {"test": "stub"})
        self.sent = []
        self.comments = []
        self.error = None
        self.probes = 0
        self.polled = asyncio.Event()

    async def client(self, *args, **kwargs):
        return self

    async def check_credentials(self):
        self.probes += 1
        return {"uid": self.credentials.uid}

    async def fetch_notifications(self, *args, **kwargs):
        self.polled.set()
        return ApiPage([])

    async def fetch_feed(self, *, offset):
        return ApiPage(
            [
                {
                    "link_id": "501",
                    "title": "游戏讨论",
                    "content": "这个周末一起玩什么",
                    "user": {"uid": "100"},
                }
            ]
        )

    async def fetch_thread_context(self, post_id, **kwargs):
        return ThreadContext(post_id, "游戏讨论", "周末的游戏", "100", "作者", [])

    async def send_comment(self, route, text, *, before_write):
        await before_write()
        self.sent.append((route.post_id, text))
        if self.error:
            raise self.error
        return SendResult("888", True)

    async def recent_comments(self, route, *, limit):
        return self.comments


@pytest.fixture
async def stack(tmp_path, fake_config, monkeypatch):
    fake_config["profiles"][0]["dry_run"] = False
    fake_config["proactive_feed"]["enabled"] = True
    rt = RuntimeServices(fake_config, tmp_path)
    server = Server()
    rt.get_client = server.client
    rt.auth._client_factory = server.client
    rt.credentials.save(server.credentials)
    await rt.ensure_started()
    bind_runtime(rt)
    queue = asyncio.Queue()
    ad = XiaoheihePlatformAdapter({"profile_id": "default"}, {}, queue)
    ad._context_builder = ContextBuilder()
    monkeypatch.setattr(REQUEST, "username", "admin")
    monkeypatch.setattr(REQUEST, "_json", {})
    monkeypatch.setattr(REQUEST, "query", Query({}))
    try:
        yield SimpleNamespace(
            rt=rt,
            repo=rt.repository,
            db=rt.database,
            ad=ad,
            queue=queue,
            server=server,
            api=WebApiController(rt),
        )
    finally:
        unbind_runtime(rt)
        await rt.close()


def worker(x):
    svc = make_service(x.repo, [], x.ad._dispatch)
    svc.client = x.server
    svc.config = x.rt.config.snapshot()
    svc.profile = svc.config["profiles"][0]
    return svc


async def generate(x, reply="AI 初稿"):
    feed = x.rt.feed_service("default", x.server, x.ad._dispatch_synthetic)
    task = asyncio.create_task(feed.run_once())
    try:
        event = await asyncio.wait_for(x.queue.get(), 1)
        await event.send(MessageChain([Plain(reply)]))
        return event
    finally:
        assert await task == 1


async def process(x, svc):
    _, _, n = svc._queue.get_nowait()
    task = asyncio.create_task(svc._handle(n))
    try:
        event = await asyncio.wait_for(x.queue.get(), 1)
        await event.send(MessageChain([Plain("恢复后的草稿")]))
        return event
    finally:
        await task


@pytest.mark.parametrize("startup", [False, True])
async def test_retry_keeps_review_and_simulation_after_live_toggle(stack, startup):
    x = stack
    first = await generate(x, "")
    assert first.capture_candidate and first.dry_run
    await x.db.execute("UPDATE incoming_events SET next_retry_at=0")
    changed = x.rt.config.snapshot()
    changed["proactive_feed"].update(dry_run=False, review_required=False)
    await x.rt.config.save(changed)
    svc = worker(x)
    assert await (svc.recover_pending() if startup else svc.recover_retries()) == 1
    second = await process(x, svc)
    assert second.proactive and second.dry_run and second.capture_candidate
    assert not x.server.sent
    assert (await x.repo.today_counters("default"))["proactive_count"] == 2
    candidates = await x.repo.list_feed_candidates()
    assert len(candidates) == 1 and candidates[0]["post_id"] == "501"
    assert candidates[0]["generated_text"] == "恢复后的草稿"
    assert candidates[0]["account_uid"] == "bot"
    assert len(await x.db.fetchall("SELECT * FROM reply_runs")) == 2


async def preview(x, text="人工修改"):
    REQUEST._json = {"edited_text": text}
    result = await x.api.feed_preview("1")
    assert result["status_code"] == 200, result
    data = result["json"]
    REQUEST._json.update(intent=data["intent"], revision=data["revision"])
    return data


async def test_stale_blank_disabled_and_switched_approval(stack):
    x = stack
    x.rt.config.raw["proactive_feed"]["dry_run"] = False
    await generate(x)
    x.rt.config.raw["proactive_feed"]["dry_run"] = True
    REQUEST._json = {"edited_text": "  "}
    assert (await x.api.feed_approve("1"))["status_code"] == 400
    saved = await preview(x, "文字" * 400)
    assert saved["intent"] == "simulate"
    assert len(saved["text"]) == 500
    config = x.rt.config.snapshot()
    config["proactive_feed"]["dry_run"] = False
    await x.rt.config.save(config)
    assert (await x.api.feed_approve("1"))["status_code"] == 409
    await preview(x)
    REQUEST._json["intent"] = "simulate"
    assert (await x.api.feed_approve("1"))["status_code"] == 409
    REQUEST._json["intent"] = "publish"
    REQUEST._json["edited_text"] = "换稿"
    assert (await x.api.feed_approve("1"))["status_code"] == 409
    x.server.credentials.uid = "other"
    assert (await x.api.feed_approve("1"))["status_code"] == 400
    x.server.credentials.uid = "bot"
    config["profiles"][0]["enabled"] = False
    await x.rt.config.save(config)
    assert (await x.api.feed_approve("1"))["status_code"] == 400
    config["profiles"][0]["enabled"] = True
    config["proactive_feed"]["enabled"] = False
    await x.rt.config.save(config)
    assert (await x.api.feed_preview("1"))["status_code"] == 400
    assert not x.server.sent


async def test_reviewed_rate_limit_keeps_exact_edit_and_requires_reapproval(stack):
    x = stack
    x.rt.config.raw["proactive_feed"]["dry_run"] = False
    await generate(x)
    assert (await preview(x))["intent"] == "publish"
    x.server.error = RateLimitedError(
        "限流", status_code=429, category="rate_limited", retry_after=90
    )
    start = time.time()
    assert (await x.api.feed_approve("1"))["status_code"] == 429
    candidate = await x.repo.feed_candidate(1)
    assert candidate["status"] == "pending" and candidate["edited_text"] == "人工修改"
    assert candidate["retry_after"] >= start + 90
    assert await worker(x).recover_retries() == await worker(x).recover_pending() == 0
    assert (await x.api.feed_approve("1"))["status_code"] == 400
    x.server.error = None
    await x.db.execute("UPDATE feed_candidates SET retry_after=0")
    assert (await x.api.feed_approve("1"))["status_code"] == 409
    await preview(x)
    results = await asyncio.gather(x.api.feed_approve("1"), x.api.feed_approve("1"))
    assert sum(r["status_code"] == 200 for r in results) == 1
    assert x.server.sent == [("501", "人工修改")] * 2
    assert (await x.repo.feed_candidate(1))["status"] == "sent"
    assert (await x.repo.list_events())["items"][0]["metrics"]["send_ms"] is not None


async def test_review_simulation_has_no_send_and_no_reapproval(stack):
    x = stack
    await generate(x)
    x.rt.config.raw["proactive_feed"]["dry_run"] = False
    assert (await preview(x))["intent"] == "simulate"
    assert (await x.api.feed_approve("1"))["json"]["result"] == "dry_run"
    assert (await x.api.feed_approve("1"))["status_code"] == 409
    saved = (await x.repo.list_events())["items"][0]
    assert saved["status"] == "dry_run" and saved["reply_text"] == "人工修改"
    assert not await x.repo.claim_feed_candidate_for_send(1, "误发")
    assert not x.server.sent


async def test_manual_draft_only_survives_fresh_poll(stack):
    x = stack
    item = notice("retry", time.time())
    eid = await x.repo.claim_event(item)
    await x.repo.mark_event(eid, EventState.DEAD_LETTER, error="模型没有回复")
    event = (await x.repo.list_events())["items"][0]
    REQUEST._json = {"confirm": True, "updated_at": event["updated_at"], "profile_id": "default"}
    assert (await x.api.regenerate(str(eid)))["json"]["queued"]
    assert (await x.api.regenerate(str(eid)))["status_code"] == 409
    service = worker(x)
    assert await service.enqueue(item)
    result = await process(x, service)
    assert result.draft_only and result.dry_run
    assert not x.server.sent and not await x.repo.due_retry_events()
    row = (await x.repo.list_events())["items"][0]
    assert row["status"] == "draft"
    assert row["metrics"]["queue_ms"] >= 0 and row["metrics"]["read_ms"] >= 0


async def test_unknown_must_match_account_route_body_and_time_never_resends(stack):
    x = stack
    item = notice("unknown", time.time())
    item.account_uid = "bot"
    eid = await x.repo.claim_event(item)
    x.server.error = SendUncertainError("未知", category="send_unknown")
    with pytest.raises(SendUncertainError):
        await x.rt.deliver(event_id=eid, route=item.route, content="一条回复", dry_run=False)
    row = (await x.repo.list_events())["items"][0]
    REQUEST._json = {"confirm": True, "updated_at": row["updated_at"], "profile_id": "default"}
    assert (await x.api.regenerate(str(eid)))["status_code"] == 400
    ok = {
        "user": {"uid": "bot"},
        "post_id": "post",
        "root_id": "root",
        "reply_id": "root",
        "content": "一条回复",
        "comment_id": "555",
        "created_at": time.time(),
    }
    x.server.comments = [
        dict(ok, **change)
        for change in (
            {"user": {"uid": "other"}},
            {"post_id": "no"},
            {"content": "其他回复"},
            {"created_at": time.time() - 300},
        )
    ]
    assert not (await x.api.verify(str(eid)))["json"]["confirmed"]
    x.server.comments.append(ok)
    assert (await x.api.verify(str(eid)))["json"]["confirmed"]
    assert (await x.repo.list_events())["items"][0]["status"] == "sent"
    assert await x.repo.is_self_comment("default", "555")
    assert len(x.server.sent) == 1


async def test_proactive_legacy_and_author_blocked_on_restart(stack):
    x = stack
    item = replace(
        notice("1", time.time()),
        post_author_uid="40001",
        image_urls=["https://images.example.test/1.jpg"],
    )
    eid = await x.repo.claim_event(item)
    await x.repo.schedule_retry(eid, "queue", max_retries=3)
    await x.db.execute("UPDATE incoming_events SET next_retry_at=0")
    await x.repo.claim_event(
        replace(
            notice("2", time.time()),
            event_type=NotificationType.PROACTIVE_FEED,
            post_author_uid="other",
        )
    )
    svc = worker(x)
    svc.permissions.author_blacklist.add("40001")
    assert await svc.recover_pending() == 2
    while not svc._queue.empty():
        _, _, n = svc._queue.get_nowait()
        if n.external_event_id == item.external_event_id:
            assert n.post_author_uid == "40001"
            assert n.image_urls == item.image_urls
        else:
            assert n.post_author_uid == "other" and not n.image_urls
        await svc._handle(n)
    assert {row["status"] for row in (await x.repo.list_events())["items"]} == {
        "dead_letter",
        "ignored",
    }
    assert not x.server.sent and x.queue.empty()


async def test_poll_recovers_after_403_but_not_invalid_credentials(stack):
    x = stack
    x.rt.config.raw["proactive_feed"]["enabled"] = False
    await x.repo.update_account_state(
        "default", status="failed", consecutive_403=1, circuit_open_until=time.time() + 0.12
    )
    assert (await x.rt.status())["profiles"][0]["polling_state"] == "paused"
    runner = asyncio.create_task(x.ad.run())
    try:
        await asyncio.wait_for(x.server.polled.wait(), 2)
        assert x.server.probes == 1
        assert (await x.rt.status())["profiles"][0]["polling_state"] == "polling"
        poller = x.rt.tasks._tasks["xhh-poll-default"]
        await x.rt._on_auth_invalid("default", 401)
        await asyncio.wait_for(asyncio.gather(poller, return_exceptions=True), 2)
        assert "xhh-poll-default" not in x.rt.tasks.task_names()
        await x.repo.update_account_state("default", circuit_open_until=time.time() - 1)
        x.ad.request_refresh()
        await asyncio.sleep(0.05)
        assert (await x.rt.status())["profiles"][0]["polling_state"] == "login"
        assert x.server.probes == 1
        assert not x.server.sent
    finally:
        await x.ad.terminate()
        await runner


async def test_non_polling_config_changes_do_not_restart_workers(stack):
    x = stack
    x.rt.register_adapter(x.ad)
    x.ad._refresh.clear()
    config = x.rt.config.snapshot()
    assert await x.rt.config.save(config) == set()
    config["logging"]["level"] = "WARNING"
    config["retention"]["dry_run_days"] = 20
    await x.rt.config.save(config)
    assert not x.ad._refresh.is_set()
    config["profiles"].append(dict(config["profiles"][0], profile_id="backup"))
    await x.rt.config.save(config)
    assert not x.ad._refresh.is_set()
    config["profiles"][0]["enabled"] = False
    await x.rt.config.save(config)
    assert x.ad._refresh.is_set()


class OffsetServer:
    def __init__(self, size):
        self.rows = [
            replace(notice(str(i), time.time()), external_event_id=str(i))
            for i in range(size, 0, -1)
        ]
        self.offsets = []
        self.fail_once = None

    async def fetch_notifications(self, event_type, *, cursor, page, page_size):
        start = int(cursor or 0)
        self.offsets.append(start)
        if self.fail_once == start:
            self.fail_once = None
            raise ValueError("模拟中断")
        end = start + page_size
        return ApiPage(
            [{"notification": row} for row in self.rows[start:end]], str(end), end < len(self.rows)
        )


def reader(repo, server, budget):
    svc = make_service(repo, [], None, backfill=100)
    svc.profile["poll_replies"] = False
    svc.config["polling"]["max_pages_per_poll"] = budget
    svc.client = server
    return svc


async def test_first_scan_100_lasts_across_crash_and_new_head(repository):
    server = OffsetServer(115)
    server.fail_once = 40
    with pytest.raises(ValueError, match="模拟中断"):
        await reader(repository, server, 3).poll_once()
    state = await repository.notification_backfill("default", "mention:initial")
    assert state["remaining"] == 60
    server.rows.insert(0, replace(notice("116", time.time()), external_event_id="116"))
    svc = reader(repository, server, 3)
    for _ in range(5):
        await svc.poll_once()
    assert (await repository.list_events())["total"] == 101
    assert await repository.event_exists("default", "16")
    assert not await repository.event_exists("default", "15")
    assert await repository.notification_backfill("default", "mention:initial") is None


async def test_one_page_polls_drain_duplicate_comment_gap(repository):
    server = OffsetServer(26)
    server.rows[1].external_comment_id = server.rows[0].external_comment_id
    await repository.initialize_notification_cursor("default", "mention", "1")
    svc = reader(repository, server, 1)
    for _ in range(5):
        await svc.poll_once()
    assert (await repository.list_events())["total"] == 24
    assert await repository.notification_cursor("default", "mention") == "26"
    assert await repository.notification_backfill("default", "mention") is None
    assert 20 in server.offsets and len(server.offsets) == 5


@pytest.mark.parametrize("status,expected", [(0, 2), (401, 1), (403, 1), (429, 1)])
async def test_notification_failures_isolated_unless_account_wide(repository, status, expected):
    svc = make_service(repository, [], None, backfill=1)
    calls = []

    async def fetch(event_type, **kwargs):
        calls.append(event_type)
        if event_type == NotificationType.MENTION:
            raise XiaoheiheApiError("upstream", status_code=status)
        return ApiPage([{"notification": notice("ok", time.time())}])

    svc.client.fetch_notifications = fetch
    with pytest.raises(XiaoheiheApiError):
        await svc.poll_once()
    assert len(calls) == expected
    assert (await repository.list_events())["total"] == expected - 1


async def test_legacy_notification_uses_nested_author_parser(repository):
    import json

    from tests.helpers import load_fixture
    from xiaoheihe.parsers import parse_notifications

    packet = load_fixture("notifications_reference_messages.json")
    raw = packet["result"]["messages"][0]
    raw["comment_a_images"] = ["https://example.test/abc.jpg"]
    n = parse_notifications("default", packet, NotificationType.MENTION).items[0]["notification"]
    await repository.claim_event(n)
    row = dict(await repository.db.fetchone("SELECT * FROM incoming_events"))
    row["raw_json"] = json.dumps(raw)
    old = _notification_from_row(row, "default")
    assert old.post_author_uid == n.post_author_uid == "40001"
    assert old.image_urls == n.image_urls == raw["comment_a_images"]


async def test_daily_metrics_reports_missing_usage_and_rollup(stack):
    x = stack
    eid = await x.repo.claim_event(notice("a", time.time()))
    first = ReplyMetrics(queue_ms=50, read_ms=10, compress_calls=1, image_hits=2)
    first.model_start = time.monotonic() - 0.2
    first.main_response(
        SimpleNamespace(usage=SimpleNamespace(input_cached=10, input_other=90, output=22))
    )
    first.usage(SimpleNamespace(usage={"prompt_tokens": 11, "completion_tokens": 20}))
    await first.record(x.db, eid, "default")
    second = ReplyMetrics(started_at=time.time() - 86400)
    second.main_response(SimpleNamespace())
    await second.record(x.db, eid, "default")
    assert not (await usage_by_day(x.db, 7, "other"))["items"]
    REQUEST.query = Query({"days": 7, "profile_id": "default"})
    rows = (await x.api.usage())["json"]["items"]
    assert len(rows) == 2 and rows[0]["usage_reports"] == 2
    assert rows[0]["input_tokens"] == 111 and rows[0]["cached_tokens"] == 10
    assert rows[0]["queue_ms"] == 50 and rows[0]["queue_samples"] == 1
    assert rows[0]["model_ms"] >= 190 and rows[0]["model_samples"] == 1
    assert rows[0]["send_samples"] == 0 and rows[0]["send_ms"] is None
    assert rows[0]["output_tokens"] == 42 and rows[0]["image_hits"] == 2
    assert rows[1]["usage_reports"] == 0 and rows[1]["main_calls"] == 1
    assert len((await usage_by_day(x.db, 1))["items"]) == 1
    REQUEST.query = Query({"days": 8})
    assert (await x.api.usage())["status_code"] == 400
    REQUEST.username = None
    assert (await x.api.usage())["status_code"] == 401
    assert (await x.api.verify("1"))["status_code"] == 401
    assert (await x.api.feed_preview("1"))["status_code"] == 401


async def test_shared_image_call_keeps_survivor_after_owner_timeout():
    shared = ImageCalls()
    gate = asyncio.Event()
    calls = []

    async def provider():
        calls.append(1)
        await gate.wait()
        return SimpleNamespace(usage={"input": 100, "output": 30})

    first, second = ReplyMetrics(), ReplyMetrics()
    a = asyncio.create_task(shared.run(("x",), provider, 0.03, first))
    b = asyncio.create_task(shared.run(("x",), provider, 2, second))
    with pytest.raises(TimeoutError):
        await a
    gate.set()
    await b
    assert not shared.calls and len(calls) == 1
    assert first.image_calls == 1 and second.image_hits == 1
    assert first.input_tokens + second.input_tokens == 100
    gate.clear()
    with pytest.raises(TimeoutError):
        await shared.run(("x",), provider, 0.01, ReplyMetrics())
    assert not shared.calls


async def test_draft_pruning_and_candidate_terminal_states(stack):
    x = stack
    await generate(x)
    assert await x.repo.expire_candidates(time.time() + 1) == 1
    assert (await x.repo.list_events())["items"][0]["status"] == "ignored"
    note = notice("dummy", time.time())
    eid = await x.repo.claim_event(note)
    await x.rt.deliver(event_id=eid, route=note.route, content="模拟内容", dry_run=True)
    retention = x.rt.config.snapshot()["retention"]
    await x.repo.prune_event_bodies(retention, now=time.time() + 31 * 86400)
    assert (await x.repo.latest_outgoing_for_event(eid))["content"] is None
    assert (await x.repo.feed_candidate(1))["generated_text"] == ""
    assert all(not r["reply_text"] for r in (await x.repo.list_events())["items"])
    await x.repo.cleanup(retention, now=time.time() + 366 * 86400)
    assert not (await x.repo.list_events())["items"]


async def test_write_guard_rechecks_after_client_throttle(stack):
    from tests.test_api_client import client_with_handler

    x = stack
    requests = []
    client, http = client_with_handler(requests.append)

    async def get_client(profile_id):
        return client

    async def change_policy():
        settings = x.rt.config.snapshot()
        settings["profiles"][0]["dry_run"] = True
        await x.rt.config.save(settings)

    client._limiter.wait = change_policy
    x.rt.get_client = get_client
    item = notice("late", time.time())
    eid = await x.repo.claim_event(item)
    try:
        with pytest.raises(XiaoheiheApiError, match="发送策略"):
            await x.rt.deliver(
                event_id=eid,
                route=item.route,
                content="不得发出",
                account_uid=client.credentials.uid,
                dry_run=False,
            )
        assert requests == []
        assert (await x.repo.list_events())["items"][0]["status"] == "dead_letter"
    finally:
        await http.aclose()


async def test_rate_limited_passive_waits_for_server_delay(stack):
    x = stack
    item = notice("429", time.time())
    eid = await x.repo.claim_event(item)
    x.server.error = RateLimitedError(
        "限流", status_code=429, category="rate_limited", retry_after=90
    )
    start = time.time()
    with pytest.raises(RateLimitedError):
        await x.rt.deliver(event_id=eid, route=item.route, content="正常回复", dry_run=False)
    row = (await x.repo.list_events())["items"][0]
    assert row["next_retry_at"] >= start + 90 and row["failure_category"] == "限流"
    assert await worker(x).recover_pending() == 0
    assert len(x.server.sent) == 1


@pytest.mark.parametrize("failure", [asyncio.CancelledError, RuntimeError])
async def test_pending_review_survives_dispatch_cleanup(stack, failure):
    x = stack
    item = replace(
        notice("review", time.time()),
        event_type=NotificationType.PROACTIVE_FEED,
        delivery_mode="review",
        account_uid="bot",
    )
    eid = await x.repo.claim_event(item)

    async def capture_then_fail(event_id, notification, *args):
        await x.rt.capture_feed_candidate(
            event_id=event_id,
            route=notification.route,
            content="等待人工审核",
            metadata={"account_uid": "bot"},
            generated_ms=85,
        )
        raise failure("清理中断")

    service = worker(x)
    service.dispatch = capture_then_fail
    with pytest.raises(failure, match="清理中断"):
        await service._handle(item, event_id=eid)
    await x.rt.fail_reply(event_id=eid, route=item.route, error="收尾异常", generated_ms=99)
    assert await x.repo.schedule_retry(eid, "再次取消", max_retries=0) == EventState.GENERATED
    record = (await x.repo.list_events())["items"][0]
    assert record["retry_count"] == 0 and record["next_retry_at"] is None
    assert record["generated_ms"] == 85 and not record["error"]
    assert await x.repo.reject_feed_candidate(1)
    assert (await x.repo.list_events())["items"][0]["status"] == "ignored"


@pytest.mark.parametrize(
    "interrupt_after", ["BEGIN IMMEDIATE", "INSERT OR IGNORE INTO feed_candidates"]
)
async def test_cancelled_candidate_transaction_rolls_back(stack, monkeypatch, interrupt_after):
    x = stack
    item = replace(notice("atomic", time.time()), event_type=NotificationType.PROACTIVE_FEED)
    eid = await x.repo.claim_event(item)
    await x.repo.mark_event(eid, EventState.DISPATCHED)
    execute = x.db.connection.execute

    async def interrupt(sql, *args):
        cursor = await execute(sql, *args)
        if interrupt_after in sql:
            raise asyncio.CancelledError("中断写入")
        return cursor

    async def capture():
        return await x.rt.capture_feed_candidate(
            event_id=eid, route=item.route, content="待审", metadata={}, generated_ms=12
        )

    with monkeypatch.context() as patch:
        patch.setattr(x.db.connection, "execute", interrupt)
        with pytest.raises(asyncio.CancelledError, match="中断写入"):
            await capture()
    assert not x.db.connection.in_transaction
    assert not await x.db.fetchone("SELECT 1 FROM feed_candidates")
    assert (await x.repo.list_events())["items"][0]["status"] == "dispatched"
    assert await capture()
    assert (await x.repo.list_events())["items"][0]["status"] == "generated"


async def test_missing_event_keeps_original_cancellation(stack):
    x = stack
    item = notice("deleted", time.time())
    eid = await x.repo.claim_event(item)

    async def remove_then_cancel(*args):
        await x.db.execute("DELETE FROM incoming_events WHERE id=?", (eid,))
        raise asyncio.CancelledError("已取消")

    service = worker(x)
    service.dispatch = remove_then_cancel
    with pytest.raises(asyncio.CancelledError, match="已取消"):
        await service._handle(item, event_id=eid)


@pytest.mark.parametrize("new_count", [1, 20, 42])
async def test_unread_first_history_page_excludes_new_arrivals(repository, new_count):
    server = OffsetServer(15)
    service = reader(repository, server, 3)
    service.config["polling"]["initial_backfill_count"] = 3

    async def interrupted(_):
        raise RuntimeError("首条落库前中断")

    service._accept = interrupted
    with pytest.raises(RuntimeError, match="首条落库前中断"):
        await service.poll_once()
    state = await repository.notification_backfill("default", "mention:initial")
    assert state["next_offset"] == 0 and state["anchor_id"] == "15"
    restored = reader(repository, OffsetServer(15 + new_count), 3)
    for _ in range(6):
        await restored.poll_once()
    assert (await repository.list_events())["total"] == new_count + 3
    assert await repository.event_exists("default", "15")
    assert await repository.event_exists("default", "13")
    assert not await repository.event_exists("default", "12")
    assert not await repository.notification_backfill("default", "mention:initial")


@pytest.mark.parametrize("code", [401, 403])
async def test_auth_invalid_during_throttle_preserves_review(stack, code):
    from tests.test_api_client import client_with_handler

    x = stack
    x.rt.config.raw["proactive_feed"]["dry_run"] = False
    await generate(x)
    await preview(x)
    requests = []
    client, http = client_with_handler(requests.append)
    client.credentials = x.server.credentials

    async def get_client(profile):
        return client

    async def invalidate():
        await x.repo.update_account_state(
            "default",
            status="credential_invalid" if code == 401 else "failed",
            circuit_open_until=0 if code == 401 else time.time() + 600,
        )

    x.rt.get_client = get_client
    client._limiter.wait = invalidate
    try:
        result = await x.api.feed_approve("1")
        assert not requests
        assert result["status_code"] == 409
        candidate = await x.repo.feed_candidate(1)
        assert candidate["status"] == "pending" and candidate["edited_text"] == "人工修改"
        assert not await x.repo.due_retry_events()
    finally:
        await http.aclose()


@pytest.mark.parametrize("signature", [None, 42, [], "非 ASCII 签名", "0" * 64])
async def test_malformed_preview_revision_is_rejected(stack, signature):
    x = stack
    await generate(x)
    await preview(x)
    REQUEST._json["revision"] = signature
    assert (await x.api.feed_approve("1"))["status_code"] == 409
    assert (await x.repo.feed_candidate(1))["status"] == "pending"
    assert not x.server.sent


async def test_completed_failed_shared_image_call_is_not_reused():
    calls = ImageCalls()
    fresh = ReplyMetrics()
    key = ("profile", "post")
    readers = []

    async def success():
        return SimpleNamespace(usage={"input": 23, "output": 6})

    async def first():
        # Run the next reader after this task fails but before its owner detaches.
        readers.append(asyncio.create_task(calls.run(key, success, 1, fresh)))
        raise ValueError("首个请求失败")

    with pytest.raises(ValueError, match="首个请求失败"):
        await calls.run(key, first, 1, ReplyMetrics())
    await readers[0]
    assert fresh.image_calls == 1 and fresh.image_hits == 0
    assert fresh.input_tokens == 23 and not calls.calls
