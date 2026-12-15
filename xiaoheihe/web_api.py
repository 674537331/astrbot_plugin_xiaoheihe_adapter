from __future__ import annotations

import hmac
import json
import secrets
import time
from collections.abc import Callable
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

from astrbot.api.web import error_response, json_response, request, stream_response

from . import __version__
from .api_client import XiaoheiheApiError
from .config_service import DEFAULT_CONFIG, ConfigValidationError
from .metrics import usage_by_day
from .runtime import PLUGIN_NAME, RuntimeServices
from .security import (
    SecurityError,
    redact_data,
    redact_text,
    sanitize_reply_text,
    validate_profile_id,
)
from .topic_service import (
    fetch_topic_catalog,
    fetch_topic_feed,
    normalize_topic_id,
    normalize_topic_ids,
)


class WebApiController:
    def __init__(
        self,
        runtime: RuntimeServices,
        provider_supplier: Callable[[], list[dict[str, str]]] | None = None,
    ) -> None:
        self._preview_key = secrets.token_bytes(32)
        self.runtime = runtime
        self.provider_supplier = provider_supplier or (lambda: [])

    def register(self, context) -> None:
        routes = (
            ("status", self.status, ["GET"], "小黑盒状态总览"),
            (
                "status/provider-cooldown/clear",
                self.clear_provider_cooldown,
                ["POST"],
                "手动结束辅助模型冷却",
            ),
            ("auth/qr", self.auth_qr, ["POST"], "获取小黑盒登录二维码"),
            ("auth/status", self.auth_status, ["GET"], "读取登录状态"),
            ("auth/check", self.auth_check, ["POST"], "检查扫码或凭证"),
            ("auth/logout", self.auth_logout, ["POST"], "安全登出"),
            ("config", self.config_get, ["GET"], "读取插件配置"),
            ("config/schema", self.config_schema, ["GET"], "读取配置界面定义"),
            ("config/save", self.config_save, ["POST"], "保存插件配置"),
            ("config/defaults", self.config_defaults, ["GET"], "读取默认配置"),
            ("events", self.events, ["GET"], "查询事件记录"),
            ("usage", self.usage, ["GET"], "按天查询模型消耗"),
            ("events/<event_id>/regenerate", self.regenerate, ["POST"], "仅生成新草稿"),
            ("events/<event_id>/verify", self.verify, ["POST"], "只读核对评论"),
            (
                "feed/candidates/<candidate_id>/preview",
                self.feed_preview,
                ["POST"],
                "预览审核正文及生效策略",
            ),
            ("feed/candidates", self.feed_candidates, ["GET"], "查询审核候选"),
            (
                "feed/topics/probe",
                self.feed_topics_probe,
                ["GET"],
                "只读探测小黑盒真实分区",
            ),
            (
                "feed/candidates/<candidate_id>/approve",
                self.feed_approve,
                ["POST"],
                "批准主动回复候选",
            ),
            (
                "feed/candidates/<candidate_id>/reject",
                self.feed_reject,
                ["POST"],
                "拒绝主动回复候选",
            ),
            (
                "feed/candidates/reject-expired",
                self.feed_reject_expired,
                ["POST"],
                "批量拒绝过期候选",
            ),
            ("logs", self.logs, ["GET"], "查询脱敏结构化日志"),
            ("logs/stream", self.logs_stream, ["GET"], "订阅脱敏日志 SSE"),
            ("storage", self.storage, ["GET"], "读取存储状态"),
            ("storage/cleanup-preview", self.cleanup_preview, ["GET"], "预览清理"),
            ("storage/cleanup", self.cleanup_run, ["POST"], "执行安全清理"),
            ("diagnostics", self.diagnostics, ["GET"], "导出脱敏诊断"),
        )
        for suffix, handler, methods, description in routes:
            context.register_web_api(
                f"/{PLUGIN_NAME}/{suffix}",
                handler,
                methods,
                description,
            )

    def _unauthorized(self):
        if not request.username:
            return error_response("需要已认证的 AstrBot Dashboard 会话", status_code=401)
        return None

    async def status(self):
        if response := self._unauthorized():
            return response
        try:
            return json_response(await self.runtime.status())
        except Exception as exc:
            return error_response(f"读取状态失败: {_safe_error(exc)}", status_code=500)

    async def clear_provider_cooldown(self):
        if response := self._unauthorized():
            return response
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("冷却操作请求体必须是对象", status_code=400)
        try:
            profile_id = validate_profile_id(str(payload.get("profile_id", "default")))
            purpose = str(payload.get("purpose", "")).strip()
            provider_id = str(payload.get("provider_id", "")).strip()
            if purpose not in {"context", "image"}:
                raise ValueError("purpose 必须是 context 或 image")
            if not provider_id or len(provider_id) > 256:
                raise ValueError("provider_id 无效")
            cleared = self.runtime.clear_auxiliary_provider_cooldown(
                profile_id,
                purpose,
                provider_id,
            )
            return json_response({"cleared": cleared})
        except (SecurityError, ValueError) as exc:
            return error_response(str(exc), status_code=400)

    async def auth_qr(self):
        if response := self._unauthorized():
            return response
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("登录请求体必须是对象", status_code=400)
        try:
            profile_id = validate_profile_id(str(payload.get("profile_id", "default")))
            self.runtime.config.profile(profile_id)
            await self.runtime.ensure_started()
            result = await self.runtime.auth.request_qr(profile_id)
            await self.runtime.notify_profile_changed(
                profile_id,
                preserve_anonymous=True,
            )
            return json_response(result)
        except (SecurityError, ConfigValidationError, ValueError) as exc:
            return error_response(str(exc), status_code=400)
        except Exception as exc:
            return error_response(f"获取二维码失败: {_safe_error(exc)}", status_code=502)

    async def auth_status(self):
        if response := self._unauthorized():
            return response
        try:
            profile_id = validate_profile_id(str(request.query.get("profile_id", "default")))
            await self.runtime.ensure_started()
            return json_response(await self.runtime.auth.status(profile_id))
        except (SecurityError, ValueError) as exc:
            return error_response(str(exc), status_code=400)

    async def auth_check(self):
        if response := self._unauthorized():
            return response
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("登录请求体必须是对象", status_code=400)
        try:
            profile_id = validate_profile_id(str(payload.get("profile_id", "default")))
            await self.runtime.ensure_started()
            result = await self.runtime.auth.check(profile_id)
            if result.get("state") == "success":
                await self.runtime.notify_profile_changed(profile_id)
            return json_response(result)
        except (SecurityError, ValueError) as exc:
            return error_response(str(exc), status_code=400)
        except Exception as exc:
            return error_response(f"登录检查失败: {_safe_error(exc)}", status_code=502)

    async def auth_logout(self):
        if response := self._unauthorized():
            return response
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("登出请求体必须是对象", status_code=400)
        try:
            profile_id = validate_profile_id(str(payload.get("profile_id", "default")))
            await self.runtime.ensure_started()
            result = await self.runtime.auth.logout(profile_id)
            await self.runtime.notify_profile_changed(profile_id)
            return json_response(result)
        except (SecurityError, ValueError) as exc:
            return error_response(str(exc), status_code=400)

    async def config_get(self):
        if response := self._unauthorized():
            return response
        return json_response(self.runtime.config.snapshot())

    async def config_defaults(self):
        if response := self._unauthorized():
            return response
        return json_response(self.runtime.config.defaults())

    async def config_schema(self):
        if response := self._unauthorized():
            return response
        try:
            schema = deepcopy(self.runtime.config.ui_schema())
            providers = self._provider_options()
            provider_items = schema.get("providers", {}).get("items", {})
            for field_name in ("llm_provider_id", "image_provider_id", "context_provider_id"):
                field = provider_items.get(field_name)
                if isinstance(field, dict):
                    field["options"] = providers
            return json_response(schema)
        except ConfigValidationError as exc:
            return error_response(str(exc), status_code=500)

    async def config_save(self):
        if response := self._unauthorized():
            return response
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("配置请求体必须是对象", status_code=400)
        unknown = set(payload) - set(DEFAULT_CONFIG)
        if unknown:
            return error_response(
                f"包含不允许的配置分组: {', '.join(sorted(unknown))}",
                status_code=400,
            )
        try:
            changed = await self.runtime.config.save(payload)
            return json_response({"saved": True, "changed": sorted(changed)})
        except (ConfigValidationError, SecurityError, ValueError) as exc:
            return error_response(f"配置校验失败: {exc}", status_code=400)
        except Exception as exc:
            return error_response(f"配置保存失败: {_safe_error(exc)}", status_code=500)

    async def events(self):
        if response := self._unauthorized():
            return response
        try:
            result = await self.runtime.repository.list_events(
                profile_id=str(request.query.get("profile_id", "")),
                status=str(request.query.get("status", "")),
                uid=str(request.query.get("uid", "")),
                post_id=str(request.query.get("post_id", "")),
                keyword=str(request.query.get("keyword", "")),
                start_time=_optional_float(request.query.get("start_time")),
                end_time=_optional_float(request.query.get("end_time")),
                page=int(request.query.get("page", 1, type=int)),
                page_size=int(request.query.get("page_size", 30, type=int)),
            )
            return json_response(result)
        except (TypeError, ValueError) as exc:
            return error_response(str(exc), status_code=400)

    async def usage(self):
        if response := self._unauthorized():
            return response
        try:
            days = int(request.query.get("days", 7))
            profile = str(request.query.get("profile_id", ""))
            return json_response(await usage_by_day(self.runtime.database, days, profile))
        except (ValueError, TypeError) as exc:
            return error_response(str(exc), status_code=400)

    async def regenerate(self, event_id: str):
        return await self._event_action(event_id, regenerate=True)

    async def verify(self, event_id: str):
        return await self._event_action(event_id, regenerate=False)

    async def _event_action(self, event_id: str, *, regenerate: bool):
        if response := self._unauthorized():
            return response
        payload = await request.json(default={})
        if not isinstance(payload, dict) or payload.get("confirm") is not True:
            return error_response("请明确确认事件操作", status_code=400)
        try:
            row = await self.runtime.database.fetchone(
                "SELECT * FROM incoming_events WHERE id=?", (_positive_int(event_id, "event_id"),)
            )
            if not row:
                return error_response("事件不存在", status_code=404)
            if (
                payload.get("profile_id") != row["profile_id"]
                or payload.get("updated_at") != row["updated_at"]
            ):
                return error_response("事件状态已改变，请刷新后重试", status_code=409)
            action = self.runtime.regenerate if regenerate else self.runtime.verify_unknown
            return json_response(await action(dict(row)))
        except (ValueError, TypeError, SecurityError) as exc:
            return error_response(str(exc), status_code=400)
        except Exception as exc:
            return error_response(f"事件操作失败: {_safe_error(exc)}", status_code=502)

    async def feed_candidates(self):
        if response := self._unauthorized():
            return response
        try:
            items = await self.runtime.repository.list_feed_candidates(
                status=str(request.query.get("status", "pending")),
                limit=int(request.query.get("limit", 100, type=int)),
            )
            return json_response({"items": items})
        except ValueError as exc:
            return error_response(str(exc), status_code=400)

    async def feed_topics_probe(self):
        """Discover Xiaoheihe's real topic catalog and verify one GET-only topic feed."""

        if response := self._unauthorized():
            return response
        try:
            profile_id = validate_profile_id(str(request.query.get("profile_id", "default")))
            self.runtime.config.profile(profile_id)
            requested_topic = str(request.query.get("topic_id", "")).strip()
            if requested_topic:
                requested_topic = normalize_topic_id(requested_topic)
            await self.runtime.ensure_started()
            client = await self.runtime.get_client(profile_id)
            topics = await fetch_topic_catalog(client)
            configured_ids = normalize_topic_ids(
                self.runtime.config.snapshot()["proactive_feed"].get("topic_ids", [])
            )

            topic_by_id = {item["id"]: item for item in topics}
            candidate_ids: list[str] = []
            candidate_topics = [
                requested_topic,
                *configured_ids,
                *(item["id"] for item in topics[:5]),
            ]
            for topic_id in candidate_topics:
                if topic_id and topic_id in topic_by_id and topic_id not in candidate_ids:
                    candidate_ids.append(topic_id)

            verified_topic_id = ""
            sample_posts: list[dict[str, Any]] = []
            feed_error = ""
            for topic_id in candidate_ids[:5]:
                try:
                    page = await fetch_topic_feed(client, topic_id, limit=3)
                except Exception as exc:
                    feed_error = _safe_error(exc)
                    continue
                verified_topic_id = topic_id
                sample_posts = [
                    {
                        "post_id": str(
                            post.get("link_id", post.get("post_id", post.get("id", "")))
                        ),
                        "title": str(post.get("title", ""))[:200],
                        "created_at": post.get("created_at", 0),
                    }
                    for post in page.items[:3]
                ]
                feed_error = ""
                break

            return json_response(
                {
                    "read_only": True,
                    "profile_id": profile_id,
                    "topic_count": len(topics),
                    "topics": topics,
                    "configured_topic_ids": configured_ids,
                    "feed_verified": bool(verified_topic_id),
                    "verified_topic_id": verified_topic_id,
                    "sample_posts": sample_posts,
                    "feed_error": feed_error,
                }
            )
        except (SecurityError, ConfigValidationError, ValueError) as exc:
            return error_response(str(exc), status_code=400)
        except Exception as exc:
            return error_response(f"真实分区只读探测失败: {_safe_error(exc)}", status_code=502)

    async def feed_preview(self, candidate_id: str):
        return await self._review(candidate_id, commit=False)

    async def feed_approve(self, candidate_id: str):
        return await self._review(candidate_id, commit=True)

    async def _review(self, candidate_id: str, *, commit: bool):
        if response := self._unauthorized():
            return response
        payload = await request.json(default={})
        if not isinstance(payload, dict) or not isinstance(payload.get("edited_text"), str):
            return error_response("请填写审核正文", status_code=400)
        try:
            numeric_id = _positive_int(candidate_id, "candidate_id")
            candidate = await self.runtime.repository.feed_candidate(numeric_id)
            if not candidate:
                return error_response("候选不存在", status_code=404)
            if candidate["status"] != "pending":
                return error_response("候选已经处理，请刷新", status_code=409)
            if candidate["retry_after"] > time.time():
                raise ValueError("仍在限流等待期，请稍后重新确认")
            profile_id = validate_profile_id(candidate["profile_id"])
            client = await self.runtime.active_client(profile_id, candidate["account_uid"])
            config = self.runtime.config.snapshot()
            feed_config = config["proactive_feed"]
            if not feed_config["enabled"]:
                raise ValueError("主动刷帖已关闭，不能批准候选")
            if not payload["edited_text"].strip():
                raise ValueError("审核正文不能为空")
            text = sanitize_reply_text(
                payload["edited_text"], int(config["reply"]["max_reply_chars"])
            ).rstrip()
            preview = {
                "intent": "simulate"
                if feed_config["dry_run"] or candidate["simulation_only"]
                else "publish",
                "profile_id": profile_id,
                "post_id": candidate["post_id"],
                "uid": client.credentials.uid,
                "text": text,
            }
            material = json.dumps(
                [numeric_id, candidate["reviewed_at"], self.runtime.config.revision, preview],
                sort_keys=True,
            ).encode()
            preview["revision"] = hmac.digest(self._preview_key, material, "sha256").hex()
            if not commit:
                return json_response(preview)
            revision = payload.get("revision")
            if (
                payload.get("intent") != preview["intent"]
                or not isinstance(revision, str)
                or not revision.isascii()
                or not hmac.compare_digest(revision, preview["revision"])
            ):
                return error_response("账号、模式或正文已改变，请重新预览确认", status_code=409)
            feed = self.runtime.feed_service(profile_id, client, self._unused_synthetic_dispatch)
            result = await feed.approve(numeric_id, text, preview=candidate)
            return json_response({"approved": True, "result": result})
        except (SecurityError, ValueError) as exc:
            return error_response(str(exc), status_code=400)
        except XiaoheiheApiError as exc:
            if exc.category == "policy_changed":
                return error_response(
                    "账号或发送策略已改变，已保留编辑稿，请重新预览", status_code=409
                )
            if exc.category == "rate_limited":
                delay = max(30, int(exc.retry_after or 0))
                return error_response(
                    f"发送限流，已保留编辑稿，请在 {delay} 秒后重新确认", status_code=429
                )
            return error_response(f"批准候选失败: {_safe_error(exc)}", status_code=502)
        except Exception as exc:
            return error_response(f"批准候选失败: {_safe_error(exc)}", status_code=502)

    async def feed_reject(self, candidate_id: str):
        if response := self._unauthorized():
            return response
        try:
            numeric_id = _positive_int(candidate_id, "candidate_id")
            changed = await self.runtime.repository.reject_feed_candidate(numeric_id)
            if not changed:
                return error_response("候选不存在或已处理", status_code=409)
            return json_response({"rejected": True})
        except ValueError as exc:
            return error_response(str(exc), status_code=400)

    async def feed_reject_expired(self):
        if response := self._unauthorized():
            return response
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("批量审核请求体必须是对象", status_code=400)
        try:
            hours = int(payload.get("older_than_hours", 72))
        except (TypeError, ValueError):
            return error_response("older_than_hours 必须是整数", status_code=400)
        if not 1 <= hours <= 24 * 365:
            return error_response("older_than_hours 超出范围", status_code=400)
        count = await self.runtime.repository.expire_candidates(time.time() - hours * 3600)
        return json_response({"rejected": count})

    async def logs(self):
        if response := self._unauthorized():
            return response
        items = self.runtime.logging.list(
            level=str(request.query.get("level", "")),
            keyword=str(request.query.get("keyword", "")),
            limit=int(request.query.get("limit", 200, type=int)),
        )
        return json_response({"items": items})

    async def logs_stream(self):
        if response := self._unauthorized():
            return response

        async def stream():
            async for event in self.runtime.tasks.sse_events(max_queue=100):
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

        return stream_response(stream())

    async def storage(self):
        if response := self._unauthorized():
            return response
        await self.runtime.ensure_started()
        return json_response(
            {
                "database_size": self.runtime.repository.database_size(),
                "log_size": self.runtime.logging.total_size(),
                "counts": await self.runtime.repository.table_counts(),
                "last_cleanup_at": self.runtime.last_cleanup_at,
            }
        )

    async def cleanup_preview(self):
        if response := self._unauthorized():
            return response
        await self.runtime.ensure_started()
        preview = await self.runtime.repository.cleanup_preview(
            self.runtime.config.snapshot()["retention"]
        )
        return json_response({"preview": preview})

    async def cleanup_run(self):
        if response := self._unauthorized():
            return response
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("清理请求体必须是对象", status_code=400)
        if payload.get("confirm") is not True:
            return error_response("必须明确传入 confirm=true", status_code=400)
        await self.runtime.ensure_started()
        retention = self.runtime.config.snapshot()["retention"]
        removed = await self.runtime.repository.cleanup(retention)
        pruned = await self.runtime.repository.prune_event_bodies(retention)
        pressure = await self.runtime.repository.enforce_soft_limit(retention)
        self.runtime.last_cleanup_at = datetime.now(UTC).isoformat()
        return json_response(
            {
                "removed": removed,
                "pruned_bodies": pruned,
                "storage_pressure": pressure,
            }
        )

    async def diagnostics(self):
        if response := self._unauthorized():
            return response
        await self.runtime.ensure_started()
        payload = {
            "generated_at": datetime.now(UTC).isoformat(),
            "plugin": {"name": PLUGIN_NAME, "version": f"v{__version__}"},
            "status": await self.runtime.status(),
            "storage": await self.runtime.repository.diagnostic_snapshot(),
            "logs": self.runtime.logging.list(limit=100),
            "config": redact_data(self.runtime.config.snapshot()),
        }
        return json_response(payload)

    async def _unused_synthetic_dispatch(self, notification, metadata: dict[str, Any]) -> None:
        raise RuntimeError(f"审核发送不应创建合成事件: {notification.post_id} {metadata!r}")

    def _provider_options(self) -> list[dict[str, str]]:
        options = [{"value": "", "label": "跟随当前配置"}]
        try:
            configured = self.provider_supplier()
        except Exception:
            configured = []
        seen = {""}
        for item in configured:
            if not isinstance(item, dict):
                continue
            value = str(item.get("value", "")).strip()
            if not value or value in seen:
                continue
            seen.add(value)
            label = str(item.get("label", value)).strip() or value
            options.append({"value": value, "label": label})
        return options


def _positive_int(value: str, name: str) -> int:
    candidate = int(value)
    if candidate <= 0:
        raise ValueError(f"{name} 必须是正整数")
    return candidate


def _optional_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    return float(value)


def _safe_error(error: BaseException) -> str:
    return redact_text(str(error))[:1000]
