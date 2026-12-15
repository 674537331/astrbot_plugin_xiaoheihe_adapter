from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

from .api_client import SendUncertainError, XiaoheiheApiClient, XiaoheiheApiError
from .models import Notification, NotificationType, RoutingTarget
from .repository import Repository
from .security import clean_untrusted_text, sanitize_reply_text
from .topic_service import fetch_topic_feed, normalize_topic_ids

SyntheticDispatch = Callable[[Notification, dict[str, Any]], Awaitable[None]]
ReviewedDelivery = Callable[[RoutingTarget, str], Awaitable[dict[str, Any]]]

SKIP_PATTERN = re.compile(r"(广告|推广|抽奖|开奖|出售|收购|交易|代购|引战|骂战|互喷)", re.I)
MAX_TOPIC_FETCH_CONCURRENCY = 4

SECTION_ALIASES: dict[str, tuple[str, ...]] = {
    "all": (),
    "pc_game": ("pc游戏", "pc 游戏", "steam游戏", "steam", "单机游戏"),
    "mobile_game": ("手机游戏", "手游"),
    "console_game": ("主机游戏", "switch", "xbox", "playstation", "ps5", "ps4", "任天堂"),
    "community": ("盒友杂谈", "杂谈"),
    "daily": ("盒友日常", "日常", "生活"),
    "digital_tech": ("数码科技", "数码", "硬件", "外设", "科技"),
    "anime": ("动漫", "二次元", "漫画", "番剧", "同人"),
    "film_tv": ("影视", "电影", "电视剧", "综艺"),
    "esports": ("电竞", "赛事"),
    "guide": ("攻略", "心得", "教程"),
    "deals": ("特惠资讯", "优惠", "折扣", "史低"),
    "indie_game": ("独立游戏", "indie"),
}


def _number(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def feed_mode(settings: dict[str, Any]) -> str:
    if settings.get("dry_run", True):
        return "simulate_review" if settings.get("review_required", True) else "simulate"
    return "review" if settings.get("review_required", True) else "direct"


class FeedService:
    def __init__(
        self,
        profile_id: str,
        config: dict[str, Any],
        client: XiaoheiheApiClient,
        repository: Repository,
        synthetic_dispatch: SyntheticDispatch,
        reviewed_delivery: ReviewedDelivery,
        approval_lock: asyncio.Lock | None = None,
    ) -> None:
        self.profile_id = profile_id
        self.config = config
        self.client = client
        self.repository = repository
        self.synthetic_dispatch = synthetic_dispatch
        self.reviewed_delivery = reviewed_delivery
        self._approval_lock = approval_lock or asyncio.Lock()

        feed_config = config["proactive_feed"]
        self._topic_ids = tuple(normalize_topic_ids(feed_config.get("topic_ids", [])))
        fallback_values = feed_config.get("fallback_sources", ["all"])
        legacy_source = str(feed_config.get("source", "")).strip()
        if legacy_source and fallback_values == ["all"]:
            fallback_values = [legacy_source]
        self._fallback_sources = tuple(
            str(value) for value in fallback_values if str(value).strip()
        ) or ("all",)
        self._fallback_aliases = tuple(
            dict.fromkeys(
                alias.casefold()
                for source in self._fallback_sources
                for alias in SECTION_ALIASES.get(source, ())
            )
        )
        self._keywords = tuple(
            str(item).casefold() for item in feed_config.get("keywords", []) if str(item).strip()
        )
        self._allowed_types = frozenset(
            str(value).casefold()
            for value in feed_config.get("allowed_post_types", [])
            if str(value).strip()
        )
        self._author_blacklist = frozenset(
            str(value) for value in config["permissions"].get("author_blacklist", [])
        )

    async def run_once(self) -> int:
        feed_config = self.config["proactive_feed"]
        if not feed_config.get("enabled", False):
            return 0
        counters = await self.repository.today_counters(self.profile_id)
        daily_limit = int(feed_config["max_per_day"])
        if counters["proactive_count"] >= daily_limit:
            return 0

        posts = await self._load_feed_posts()
        generated = 0
        for post in posts:
            if generated >= int(feed_config["max_per_run"]):
                break
            post_id = str(post.get("link_id", post.get("post_id", post.get("id", ""))))
            if not post_id:
                continue
            author = post.get("author", post.get("user", {}))
            author = author if isinstance(author, dict) else {}
            author_uid = str(
                author.get(
                    "uid",
                    author.get(
                        "heybox_id",
                        author.get(
                            "heyboxid",
                            author.get("user_id", author.get("userid", author.get("id", ""))),
                        ),
                    ),
                )
            )
            if not self._eligible(post, author_uid):
                continue
            if await self.repository.has_replied_to_post(self.profile_id, post_id):
                continue
            if await self.repository.proactive_event_id(self.profile_id, post_id) is not None:
                continue
            if not await self.repository.reserve_proactive_request(self.profile_id, daily_limit):
                break
            observed_at = time.time()
            post_created_at = _number(post.get("created_at"))
            notification = Notification(
                profile_id=self.profile_id,
                external_event_id=f"feed:{post_id}",
                external_comment_id=f"feed:{post_id}",
                notification_id=f"feed:{post_id}",
                event_type=NotificationType.PROACTIVE_FEED,
                delivery_mode=feed_mode(feed_config),
                account_uid=str(getattr(getattr(self.client, "credentials", None), "uid", "")),
                sender_uid=author_uid,
                sender_nickname=str(author.get("nickname", author.get("username", ""))),
                post_id=post_id,
                root_comment_id="",
                parent_comment_id="",
                content=clean_untrusted_text(
                    str(post.get("content", post.get("description", post.get("text", "")))),
                    max_chars=4000,
                ),
                created_at=post_created_at or observed_at,
                observed_at=observed_at,
                post_author_uid=author_uid,
                explicit_wake=True,
                image_urls=[
                    str(url) for url in post.get("image_urls", []) if isinstance(url, str) and url
                ],
                raw={"event_type": "proactive_feed", "post": post},
            )
            source_topic_id = str(post.get("source_topic_id", "")).strip()
            feed_origin = str(post.get("_proactive_feed_origin", ""))
            if source_topic_id:
                source_label = f"真实分区 · {source_topic_id}"
            elif feed_origin == "recommendation_fallback":
                source_label = f"回退推荐流 · {','.join(self._fallback_sources)}"
            else:
                source_label = f"推荐流 · {','.join(self._fallback_sources)}"
            await self.synthetic_dispatch(
                notification,
                {
                    "candidate_reason": f"{source_label} · 通过安全过滤器",
                    "post_title": str(post.get("title", "")),
                    "post_author_uid": author_uid,
                    "source_topic_id": source_topic_id,
                    "feed_origin": feed_origin,
                },
            )
            generated += 1
        return generated

    async def _load_recommendation_posts(self, *, fallback: bool) -> list[dict[str, Any]]:
        page = await self.client.fetch_feed(offset=0)
        origin = "recommendation_fallback" if fallback else "recommendation"
        posts: list[dict[str, Any]] = []
        for post in page.items:
            if not isinstance(post, dict):
                continue
            item = dict(post)
            item["_proactive_feed_origin"] = origin
            posts.append(item)
        return posts

    async def _load_feed_posts(self) -> list[dict[str, Any]]:
        if not self._topic_ids:
            return await self._load_recommendation_posts(fallback=False)

        semaphore = asyncio.Semaphore(MAX_TOPIC_FETCH_CONCURRENCY)

        async def load(topic_id: str):
            async with semaphore:
                return await fetch_topic_feed(self.client, topic_id)

        results = await asyncio.gather(
            *(load(topic_id) for topic_id in self._topic_ids),
            return_exceptions=True,
        )
        successful_pages = 0
        deduplicated: dict[str, dict[str, Any]] = {}
        for result in results:
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, BaseException):
                continue
            successful_pages += 1
            for post in result.items:
                post_id = str(post.get("link_id", post.get("post_id", post.get("id", ""))))
                if not post_id:
                    continue
                existing = deduplicated.get(post_id)
                if existing is None:
                    deduplicated[post_id] = post
                    continue
                existing_topics = {
                    str(value)
                    for value in existing.get("matched_topic_ids", [])
                    if str(value).strip()
                }
                existing_topics.add(str(existing.get("source_topic_id", "")))
                existing_topics.add(str(post.get("source_topic_id", "")))
                existing["matched_topic_ids"] = sorted(value for value in existing_topics if value)

        if successful_pages == 0:
            return await self._load_recommendation_posts(fallback=True)

        return sorted(
            deduplicated.values(),
            key=lambda post: (
                _number(post.get("created_at")),
                _number(post.get("popularity_score")),
            ),
            reverse=True,
        )

    def _eligible(self, post: dict[str, Any], author_uid: str) -> bool:
        title = str(post.get("title", ""))
        body = str(post.get("content", post.get("description", post.get("text", ""))))
        text = f"{title}\n{body}".strip()
        if not text or len(clean_untrusted_text(text)) < 4:
            return False
        if SKIP_PATTERN.search(text):
            return False
        post_type = str(post.get("content_type", post.get("type", ""))).lower()
        if post_type in {"ad", "advertisement", "lottery", "trade"}:
            return False
        credentials = getattr(self.client, "credentials", None)
        self_uid = str(getattr(credentials, "uid", "") or "")
        if self_uid and author_uid == self_uid:
            return False
        if author_uid and author_uid in self._author_blacklist:
            return False
        if self._allowed_types and post_type not in self._allowed_types:
            return False

        feed_origin = str(post.get("_proactive_feed_origin", ""))
        if feed_origin.startswith("recommendation") and self._fallback_aliases:
            section_names = {
                str(value).strip().casefold()
                for value in post.get("section_names", [])
                if str(value).strip()
            }
            if not any(alias in name for alias in self._fallback_aliases for name in section_names):
                return False
        return not self._keywords or any(keyword in text.casefold() for keyword in self._keywords)

    async def approve(
        self, candidate_id: int, edited_text: str | None = None, *, preview: dict | None = None
    ) -> str:
        async with self._approval_lock:
            candidate = await self.repository.feed_candidate(candidate_id)
            if not candidate:
                raise ValueError("候选不存在")
            if preview is not None and candidate != preview:
                raise ValueError("候选已变化，请重新预览")
            if candidate["status"] != "pending":
                raise ValueError("候选已处理")
            if candidate["profile_id"] != self.profile_id:
                raise ValueError("候选账号不匹配")
            if not self.config["proactive_feed"].get("enabled") or not any(
                p.get("profile_id") == self.profile_id and p.get("enabled", True)
                for p in self.config["profiles"]
            ):
                raise ValueError("账号档案或主动刷帖已禁用")
            uid = getattr(getattr(self.client, "credentials", None), "uid", "")
            if candidate["account_uid"] and candidate["account_uid"] != uid:
                raise ValueError("候选登录账号已切换")
            if candidate["retry_after"] > time.time():
                raise ValueError("仍在限流等待期，请稍后重新确认")
            text = sanitize_reply_text(
                edited_text
                if edited_text is not None
                else candidate.get("edited_text") or candidate["generated_text"],
                int(self.config["reply"]["max_reply_chars"]),
            )
            if preview is not None and text != edited_text:
                raise ValueError("正文格式已变化，请重新预览")
            if candidate["simulation_only"] or self.config["proactive_feed"].get("dry_run", True):
                changed = await self.repository.review_feed_candidate(
                    candidate_id,
                    "approved",
                    text,
                )
                if not changed:
                    raise ValueError("候选已处理")
                return "dry_run"
            claimed = await self.repository.claim_feed_candidate_for_send(
                candidate_id,
                text,
            )
            if claimed is None:
                raise ValueError("候选已由其他审核请求处理")
            event_id = claimed.get("incoming_event_id")
            if event_id is None:
                event_id = await self.repository.proactive_event_id(
                    self.profile_id,
                    str(claimed["post_id"]),
                )
            route = RoutingTarget(
                profile_id=self.profile_id,
                post_id=str(claimed["post_id"]),
                incoming_event_id=int(event_id) if event_id is not None else None,
            )
            try:
                result = await self.reviewed_delivery(route, text)
            except asyncio.CancelledError:
                await self.repository.finish_feed_candidate_send(
                    candidate_id,
                    "send_unknown",
                    text,
                )
                raise
            except SendUncertainError:
                await self.repository.finish_feed_candidate_send(
                    candidate_id,
                    "send_unknown",
                    text,
                )
                raise
            except XiaoheiheApiError as exc:
                if exc.category in {"rate_limited", "policy_changed"}:
                    delay = max(30, exc.retry_after or 0) if exc.category == "rate_limited" else 0
                    await self.repository.db.execute(
                        """UPDATE feed_candidates SET status='pending',edited_text=?,
                               reviewed_at=?,retry_after=?
                           WHERE id=? AND status='sending'""",
                        (text, time.time(), time.time() + delay, candidate_id),
                    )
                else:
                    await self.repository.finish_feed_candidate_send(candidate_id, "failed", text)
                raise
            except Exception:
                await self.repository.finish_feed_candidate_send(
                    candidate_id,
                    "failed",
                    text,
                )
                raise
            comment_id = str(result["external_comment_id"])
            await self.repository.finish_feed_candidate_send(
                candidate_id,
                "sent",
                text,
                sent_comment_id=comment_id,
            )
            return comment_id

    async def reject(self, candidate_id: int) -> bool:
        return await self.repository.reject_feed_candidate(candidate_id)

    async def reject_expired(self, cutoff_timestamp: float) -> int:
        return await self.repository.expire_candidates(cutoff_timestamp)
