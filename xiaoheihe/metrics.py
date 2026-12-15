"""Bounded, content-free measurements for one dispatch and its model calls."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from .database import Database

SHANGHAI = timezone(timedelta(hours=8))


def elapsed(start: float) -> int:
    return max(0, round(1000 * (time.monotonic() - start)))


@dataclass(slots=True)
class ReplyMetrics:
    queue_ms: int | None = None
    read_ms: int | None = None
    compress_ms: int | None = None
    image_ms: int | None = None
    model_ms: int | None = None
    send_ms: int | None = None
    main_calls: int = 0
    image_calls: int = 0
    compress_calls: int = 0
    image_hits: int = 0
    usage_reports: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    started_at: float = field(default_factory=time.time)
    started: float = field(default_factory=time.monotonic)
    model_start: float | None = None

    def usage(self, response: Any) -> None:
        usage = getattr(response, "usage", None)
        if usage is None:
            return

        def number(key):
            val = usage.get(key) if isinstance(usage, Mapping) else getattr(usage, key, None)
            return val if type(val) is int and val >= 0 else None

        cached = number("input_cached") or 0
        other = number("input_other")
        inputs = number("input") if other is None else other + cached
        if inputs is None:
            inputs = number("prompt_tokens")
        outputs = number("output")
        if outputs is None:
            outputs = number("completion_tokens")
        if inputs is None and outputs is None:
            return
        self.input_tokens += inputs or 0
        self.cached_tokens += cached
        self.output_tokens += outputs or 0
        self.usage_reports += 1

    def main_response(self, response: Any) -> None:
        self.main_calls += 1
        self.usage(response)
        if self.model_start is not None:
            self.model_ms = (self.model_ms or 0) + elapsed(self.model_start)
            self.model_start = None

    async def record(self, db: Database, event_id: int, profile: str) -> None:
        total = elapsed(self.started) + (self.queue_ms or 0) + (self.read_ms or 0)
        await db.execute(
            """INSERT INTO reply_runs (
                event_id,profile_id,started_at,queue_ms,read_ms,compress_ms,
                image_ms,model_ms,send_ms,total_ms,main_calls,image_calls,
                compress_calls,image_hits,usage_reports,input_tokens,output_tokens,cached_tokens
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                event_id,
                profile,
                self.started_at,
                self.queue_ms,
                self.read_ms,
                self.compress_ms,
                self.image_ms,
                self.model_ms,
                self.send_ms,
                total,
                self.main_calls,
                self.image_calls,
                self.compress_calls,
                self.image_hits,
                self.usage_reports,
                self.input_tokens,
                self.output_tokens,
                self.cached_tokens,
            ),
        )


async def usage_by_day(db: Database, days: int, profile: str = "") -> dict:
    if days not in {1, 7, 30}:
        raise ValueError("统计范围应为 1、7 或 30 天")
    today = datetime.now(SHANGHAI).replace(hour=0, minute=0, second=0, microsecond=0)
    since = today - timedelta(days=days - 1)
    rows = await db.fetchall(
        """SELECT date(started_at,'unixepoch','+8 hours') AS day,
            COUNT(*) AS runs, SUM(main_calls) AS main_calls,
            SUM(image_calls) AS image_calls,SUM(compress_calls) AS compress_calls,
            SUM(image_hits) AS image_hits,SUM(usage_reports) AS usage_reports,
            SUM(input_tokens) AS input_tokens,SUM(output_tokens) AS output_tokens,
            SUM(cached_tokens) AS cached_tokens,
            SUM(queue_ms) AS queue_ms, COUNT(queue_ms) AS queue_samples,
            SUM(read_ms) AS read_ms, COUNT(read_ms) AS read_samples,
            SUM(compress_ms) AS compress_ms, COUNT(compress_ms) AS compress_samples,
            SUM(image_ms) AS image_ms, COUNT(image_ms) AS image_samples,
            SUM(model_ms) AS model_ms, COUNT(model_ms) AS model_samples,
            SUM(send_ms) AS send_ms, COUNT(send_ms) AS send_samples,
            SUM(total_ms) AS total_ms
            FROM reply_runs WHERE started_at>=? AND started_at<?
            AND (?='' OR profile_id=?) GROUP BY day ORDER BY day DESC""",
        (since.timestamp(), (today + timedelta(days=1)).timestamp(), profile, profile),
    )
    return {"days": days, "items": [dict(row) for row in rows], "timezone": "Asia/Shanghai"}


@dataclass(slots=True)
class _SharedCall:
    task: asyncio.Task
    readers: int = 0
    reported: bool = False


class ImageCalls:
    """Share only the provider request. Each reader owns its deadline and event links."""

    def __init__(self):
        self.calls: dict[tuple, _SharedCall] = {}

    async def run(
        self,
        key: tuple | None,
        factory: Callable[[], Awaitable[Any]],
        budget_seconds: float,
        metrics: ReplyMetrics,
    ) -> Any:
        started = time.monotonic()
        entry = self.calls.get(key) if key else None
        if (
            entry
            and entry.task.done()
            and (entry.task.cancelled() or entry.task.exception() is not None)
        ):
            # Older readers may still be unwinding. Their finally blocks only
            # remove the entry they own, so a replacement can start right away.
            entry = None
        owner = entry is None
        if entry is None:
            entry = _SharedCall(asyncio.create_task(factory()))
            if key:
                self.calls[key] = entry
            metrics.image_calls += 1
        entry.readers += 1
        try:
            result = await asyncio.wait_for(asyncio.shield(entry.task), budget_seconds)
            # The original caller can time out while another reader is still waiting.
            if not entry.reported:
                entry.reported = True
                metrics.usage(result)
            if not owner:
                metrics.image_hits += 1
            return result
        finally:
            metrics.image_ms = (metrics.image_ms or 0) + elapsed(started)
            entry.readers -= 1
            if not entry.readers:
                if key and self.calls.get(key) is entry:
                    self.calls.pop(key)
                if not entry.task.done():
                    entry.task.cancel()
                    await asyncio.gather(entry.task, return_exceptions=True)

    async def close(self):
        tasks = [entry.task for entry in self.calls.values()]
        self.calls.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
