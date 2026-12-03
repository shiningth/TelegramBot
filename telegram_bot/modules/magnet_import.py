from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import shutil
import threading
import time
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Any, Awaitable, Callable

from telegram_bot.config import (
    MagnetImportConfig,
    magnet_import_config_from_dict,
    migrate_magnet_import_private_replies,
    write_json_atomic,
)
from telegram_bot.shared.contracts import HandlerResult
from telegram_bot.shared.csv_prepare import PrepareResult, prepare_csv
from telegram_bot.shared.magnetboard_api import ExistingLookup, import_csv_sync, summarize_import_result
from telegram_bot.shared.telegram_download import document_name, document_size, download_document_resumable
from telegram_bot.telegram.client import TelegramAdapter

from .base import ModuleCard

logger = logging.getLogger(__name__)

Importer = Callable[..., dict[str, Any]]
_STATE_LIMIT = 200
_BEIJING = timezone(timedelta(hours=8))
_PRECHECK_MAX_RECORDS = 20_000
_PRECHECK_MAX_SITES = 10
_PRECHECK_BUDGET_SECONDS = 15.0
_FIELD_PATTERN = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_MENTION_PATTERN = re.compile(r"^@([A-Za-z0-9_]+)\s+(\S.*)$", re.S)


def render_reply(template: str, **values: Any) -> str:
    """渲染回复模板：只替换已知占位符，未知的 {xxx} 原样保留，且永不抛出异常。"""

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        return str(values[key]) if key in values else match.group(0)

    return _FIELD_PATTERN.sub(_replace, str(template or ""))


def _is_command(value: str, candidates: list[str]) -> bool:
    target = value.strip().casefold()
    if not target:
        return False
    return any(target == str(item).strip().casefold() for item in candidates if str(item).strip())


class MagnetImportModule:
    """监听指定群/用户发送的 CSV，下载后导入 MagnetBoard 并回复。"""

    def __init__(
        self,
        card: ModuleCard,
        config: MagnetImportConfig,
        project_root: Path | None = None,
        *,
        importer: Importer = import_csv_sync,
        sleep: Callable[[float], Any] = asyncio.sleep,
    ) -> None:
        self.card = card
        self.config = config
        self.project_root = project_root or Path.cwd()
        self._importer = importer
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._state_lock = threading.RLock()
        self._monitor_lock = asyncio.Lock()
        self._running = False
        self._primary_telegram: TelegramAdapter | None = None
        self._personal_monitor: TelegramAdapter | None = None
        self._monitor_detail = ""
        self._tasks: set[asyncio.Task] = set()
        self._in_progress: set[str] = set()
        self._state = self._load_state()
        self._sync_card_config()
        self.card.metrics = self._metrics()

    async def start(self) -> None:
        self._clean_download_dir()
        self._running = True
        self.card.status = "running"
        await self.refresh_personal_monitor()

    async def stop(self) -> None:
        self._running = False
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.refresh_personal_monitor()
        self.card.status = "stopped"

    def set_telegram_adapter(self, adapter: TelegramAdapter) -> None:
        self._primary_telegram = adapter

    async def refresh_personal_monitor(self, *, force: bool = False) -> None:
        async with self._monitor_lock:
            primary = self._primary_telegram
            config = self.config
            desired = None
            use_personal = self._running and config.monitor_account == "personal"
            if use_personal and primary is not None and primary.config.enabled:
                desired = replace(
                    primary.config, bot_token="", session_name=config.monitor_session_name,
                    monitor_all=False, monitored_groups=list(config.watch_chats),
                )
            monitor = self._personal_monitor
            if desired is not None and monitor and monitor.connected and not force:
                if replace(monitor.config, monitored_groups=desired.monitored_groups) == desired:
                    monitor.config.monitored_groups = desired.monitored_groups
                    return
            self._personal_monitor = None
            if monitor is not None:
                await monitor.stop()
            self._monitor_detail = "请先启用 Telegram 服务。" if use_personal and desired is None else ""
            if desired is not None:
                monitor = TelegramAdapter(
                    desired, self.project_root, self._on_personal_message, existing_user_session=True,
                )
                self._personal_monitor = monitor
                try:
                    await asyncio.wait_for(monitor.start(), timeout=15)
                    self._monitor_detail = monitor.last_error
                except Exception as exc:
                    self._monitor_detail = f"个人会话连接失败（{type(exc).__name__}）。"
                    logger.warning("CSV 个人监控连接失败: %s", type(exc).__name__)
            self.card.metrics = self._metrics()

    async def _on_personal_message(self, event: Any) -> None:
        monitor = self._personal_monitor
        if self._running and monitor is not None and monitor.client is getattr(event, "client", None):
            await self.handle_message(event, account="personal")

    async def wait_idle(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def handle_message(self, event: Any, *, account: str = "bot") -> HandlerResult:
        if self.config.monitor_account != account or "MessageEdited" in type(event).__qualname__:
            return HandlerResult.ignored(self.card.id)
        message = getattr(event, "message", event)
        chat_id = str(getattr(message, "chat_id", getattr(event, "chat_id", "")) or "")
        if chat_id not in set(self.config.watch_chats):
            return HandlerResult.ignored(self.card.id)
        client = getattr(event, "client", None)
        primary = self._primary_telegram
        reply_client = client if account == "bot" else (
            primary.client if primary and primary.config.bot_token and primary.connected else None
        )
        notify = partial(self._reply, reply_client, chat_id, standalone=account == "personal")
        command = None
        command_label = ""
        # 手动指令在任何模式下都生效；只有没匹配到指令时，才按 manual_only 决定是否走自动导入
        text = str(getattr(message, "raw_text", None) or getattr(message, "message", "") or "").strip()
        matched = self._match_manual_command(text) if (client is not None and text) else None
        if matched is not None:
            kind, word, target = matched
            command_label = f"@{target} {word}" if kind == "mention" else word
            if target:
                if account == "personal":
                    username = primary.username if reply_client is not None and primary else ""
                else:
                    me = await client.get_me()
                    username = str(getattr(me, "username", "") or "")
                if username.casefold() != target.casefold():
                    return HandlerResult.ignored(self.card.id)
            if not await self._manual_allowed(client, message, chat_id):
                if self.config.silent_denied:
                    self._note_denied(message)
                    return HandlerResult.ignored(self.card.id)
                await notify(self.config.reply_denied_text, reply_to=message.id)
                return HandlerResult.handled(self.card.id, "manual import denied")
            command = message
            message = await command.get_reply_message()
            if message is None or str(getattr(message, "chat_id", "")) != chat_id:
                await notify(
                    self.config.reply_need_reply_text,
                    reply_to=command.id,
                    command=command_label,
                )
                return HandlerResult.handled(self.card.id, "manual import needs CSV reply")
        elif self.config.manual_only:
            # 手动模式下，非指令消息一律忽略
            return HandlerResult.ignored(self.card.id)
        name = document_name(message)
        if not getattr(message, "document", None) or not name or not self._name_matches(name):
            if command is not None:
                await notify(
                    self.config.reply_not_csv_text,
                    reply_to=command.id,
                    file=name,
                )
            return HandlerResult.ignored(self.card.id)
        if command is None and not await self._sender_matches(message):
            return HandlerResult.ignored(self.card.id)

        key = f"{chat_id}:{getattr(message, 'id', '')}"
        if key in self._in_progress or key in self._state.get("processed", {}):
            if command is not None:
                await notify(
                    self.config.reply_duplicate_text,
                    reply_to=command.id,
                    file=name,
                )
            return HandlerResult.ignored(self.card.id)

        size = document_size(message)
        if size > self.config.max_file_size_mb * 1024 * 1024:
            logger.warning("Magnet import skipped oversized file %s (%s bytes)", name, size)
            self._record(key, name, "skipped", f"文件超过 {self.config.max_file_size_mb} MB", message, command)
            if command is not None or self.config.private_replies:
                await notify(
                    self.config.reply_oversized_text,
                    reply_to=command.id if command is not None else None,
                    max_size=self.config.max_file_size_mb,
                )
            return HandlerResult.handled(self.card.id, "magnet import skipped oversized file")
        if not self.config.api_username or not self.config.api_password:
            logger.warning("Magnet import skipped %s: MagnetBoard username/password not configured", name)
            self._record(key, name, "failed", "未配置 MagnetBoard 用户名/密码", message, command)
            if command is not None or self.config.private_replies:
                await notify(
                    self.config.reply_missing_credentials_text,
                    reply_to=command.id if command is not None else None,
                )
            return HandlerResult.handled(self.card.id, "magnet import missing credentials")

        client = getattr(event, "client", None)
        if client is None or not hasattr(client, "iter_download"):
            self._record(key, name, "failed", "Telegram 客户端无法下载文件", message, command)
            return HandlerResult.failed(self.card.id, "Telegram client cannot download files")

        self._in_progress.add(key)
        task = asyncio.create_task(self._process(client, message, key, name, notify, command=command))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        logger.info("Magnet import queued: chat_id=%s message_id=%s file=%s size=%s", chat_id, message.id, name, size)
        return HandlerResult.handled(self.card.id, "magnet import queued", {"file": name, "size": size})

    async def _process(
        self, client: Any, message: Any, key: str, name: str, notify: Callable[..., Awaitable[None]],
        *, command: Any = None,
    ) -> None:
        dest = self._download_dir() / f"{message.id}_{_safe_name(name)}"
        try:
            async with self._lock:
                self._set_last(name, "downloading", "")
                started = time.monotonic()
                size = await download_document_resumable(
                    client,
                    message,
                    dest,
                    retries=self.config.download_retries,
                    refetch=lambda: _refetch(client, message),
                    sleep=self._sleep,
                )
                logger.info("Magnet import downloaded %s (%s bytes) in %.1fs", name, size, time.monotonic() - started)

                self._set_last(name, "importing", "")
                started = time.monotonic()
                prepared = await asyncio.to_thread(self._prepare_csv, dest, name)
                logger.info(
                    "Magnet import prepared %s in %.1fs: %s", name, time.monotonic() - started, prepared.summary()
                )
                upload = prepared.path
                started = time.monotonic()
                try:
                    if prepared.rows == 0:
                        payload: dict[str, Any] = {
                            "success": True,
                            "data": {
                                "imported_records": 0,
                                "updated_records": 0,
                                "skipped_records": prepared.already_known,
                                "total_records": prepared.already_known,
                            },
                        }
                        logger.info("Magnet import %s: all rows already exist in momo, nothing uploaded", name)
                    else:
                        self._set_last(name, "importing", "提交 CSV 并等待 momo 导入…")
                        payload = await asyncio.to_thread(
                            self._importer,
                            self.config.api_base_url,
                            self.config.api_username,
                            self.config.api_password,
                            upload,
                            name,
                            update_existing=self.config.update_existing,
                            skip_duplicates=self.config.skip_duplicates,
                            timeout=self.config.import_timeout_seconds,
                        )
                finally:
                    if upload != dest:
                        try:
                            upload.unlink(missing_ok=True)
                        except OSError:
                            logger.warning("Failed to remove prepared CSV %s", upload, exc_info=True)
                summary = summarize_import_result(payload)
                logger.info("Magnet import finished %s in %.1fs: %s", name, time.monotonic() - started, summary)
                stats = payload.get("data") if isinstance(payload.get("data"), dict) else {}
                values = self._stat_values(
                    stats, name,
                    {
                        "total": prepared.total,
                        "valid": prepared.rows,
                        "dupes": prepared.duplicated,
                        "invalid": prepared.invalid,
                        "existing": prepared.existing,
                        "normalized": prepared.normalized,
                    },
                )
                counts = {key: values[key] for key in ("total", "imported", "skipped", "updated", "errors")}
                if prepared.rows and isinstance(counts["skipped"], int):
                    counts["skipped"] += prepared.already_known
                self._record(key, name, "imported", summary, message, command, counts=counts)

            template = self.config.manual_success_text if command is not None else self.config.reply_text
            if template.strip():
                await notify(
                    template,
                    reply_to=command.id if command is not None else message.id,
                    **values,
                )
        except asyncio.CancelledError:
            self._record(key, name, "cancelled", "服务停止，任务已取消", message, command)
            raise
        except Exception as exc:
            logger.exception("Magnet import failed for %s", name)
            self._record(key, name, "failed", str(exc)[:300], message, command)
            if command is not None or self.config.private_replies:
                await notify(
                    self.config.reply_failed_text,
                    reply_to=command.id if command is not None else None,
                    file=name,
                )
        finally:
            self._in_progress.discard(key)
            for path in (dest, dest.with_name(dest.name + ".part")):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    logger.warning("Failed to remove magnet import temp file %s", path, exc_info=True)

    def update_config(self, values: dict[str, Any]) -> None:
        data = values.get("magnet_import", values)
        if not isinstance(data, dict):
            return
        data = dict(data)
        # 后台不回显密码，留空表示保持原值
        if not str(data.get("api_password") or ""):
            data.pop("api_password", None)
        data = migrate_magnet_import_private_replies(data)
        self.config = magnet_import_config_from_dict({**asdict(self.config), **data})
        self._sync_card_config()

    def _sync_card_config(self) -> None:
        config = asdict(self.config)
        config["api_password"] = ""
        config["has_api_password"] = bool(self.config.api_password)
        self.card.config = config

    def _match_manual_command(self, text: str) -> tuple[str, str, str] | None:
        """匹配手动触发指令，返回 (类型, 触发词, 目标用户名)。

        用法：``/导入``、``/import``、``/import@bot``、``@bot 导入``、``@bot /import``。
        触发词与文案均来自面板配置，大小写不敏感，且不接受多余内容。
        """
        value = (text or "").strip()
        if not value:
            return None
        mention = _MENTION_PATTERN.match(value)
        if mention:
            word = mention.group(2).strip()
            candidates = [*self.config.manual_mention_commands, *self.config.manual_commands]
            return ("mention", word, mention.group(1)) if _is_command(word, candidates) else None
        head, _, rest = value.partition(" ")
        if rest.strip():
            return None
        word, target = head, ""
        if "@" in word:
            word, _, target = word.partition("@")
            if not target.strip():
                return None
        if _is_command(word, self.config.manual_commands):
            return ("command", word, target.strip())
        return None

    def _existing_lookup(self) -> Any:
        """导入前预检用的查询器；未配置账号时返回 None（只做哈希规范化）。"""
        if not (self.config.api_username and self.config.api_password):
            return None
        return ExistingLookup(
            self.config.api_base_url,
            self.config.api_username,
            self.config.api_password,
            source_site="ltx",
            timeout=5.0,
        )

    def _prepare_csv(self, path: Path, name: str) -> PrepareResult:
        lookup = self._existing_lookup()
        progress = self._precheck_progress(name)
        if not isinstance(lookup, ExistingLookup):
            return prepare_csv(path, lookup=lookup, progress=progress)

        def prime_sites(sites: list[str]) -> set[str]:
            self._set_last(name, "importing", "读取 momo 索引…")
            deadline = time.monotonic() + _PRECHECK_BUDGET_SECONDS
            try:
                lookup.open()
            except Exception:
                logger.warning("magnet import precheck login failed, skipping precheck", exc_info=True)
                return set()

            indexed: set[str] = set()
            for site in sites[:_PRECHECK_MAX_SITES]:
                if time.monotonic() >= deadline:
                    break
                try:
                    rows = lookup.prime(site, max_records=_PRECHECK_MAX_RECORDS, deadline=deadline)
                except Exception:
                    logger.warning("magnet import precheck failed for site=%s, rely on momo dedup", site, exc_info=True)
                    continue
                if rows is not None:
                    indexed.add(site)
                else:
                    logger.info("Magnet import %s: skipping client precheck for site=%s", name, site)
            return indexed

        try:
            # 索引查询在内存里完成，逐行创建线程任务的开销反而更高。
            return prepare_csv(path, lookup=lookup, prime_sites=prime_sites, workers=1, progress=progress)
        finally:
            lookup.close()

    def _precheck_progress(self, name: str) -> Any:
        """给 prepare_csv 的进度回调：把「预检 314/2550」写到面板状态里（限流 3 秒）。"""
        state = {"at": 0.0}

        def report(done: int, total: int) -> None:
            now = time.monotonic()
            if done < total and now - state["at"] < 3.0:
                return
            state["at"] = now
            self._set_last(name, "importing", f"预检 {done}/{total}")

        return report

    def _stat_values(self, stats: dict[str, Any], name: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        def _count(key: str) -> Any:
            value = stats.get(key)
            try:
                return int(value)
            except (TypeError, ValueError):
                return value if value is not None else 0

        values = {
            "file": name,
            "imported": _count("imported_records"),
            "updated": _count("updated_records"),
            "skipped": _count("skipped_records"),
            "errors": _count("error_records"),
            "uploaded": _count("total_records"),
            "total": 0,
            "valid": 0,
            "dupes": 0,
            "invalid": 0,
            "existing": 0,
            "normalized": 0,
        }
        if extra:
            values.update({key: value for key, value in extra.items() if key in values})
        return values

    async def _reply(
        self, client: Any, chat_id: Any, template: str, *, reply_to: Any,
        standalone: bool = False, **values: Any,
    ) -> None:
        """发送导入通知。私聊模式下取消群消息引用。"""
        text = render_reply(template, **values).strip()
        if not text:
            return
        if client is None:
            logger.warning("CSV 导入通知未发送：主 Telegram Bot 未连接")
            return
        if self.config.private_replies:
            recipient = self.config.private_reply_recipient_id
            if recipient is None:
                logger.warning("Could not send magnet import private reply: no recipient configured")
                return
            chat_id = recipient
            standalone = True
        if standalone:
            reply_to = None
        try:
            await client.send_message(int(chat_id), text, reply_to=reply_to)
        except Exception:
            logger.warning("Could not send magnet import reply to chat_id=%s", chat_id, exc_info=True)

    def _name_matches(self, name: str) -> bool:
        try:
            return re.search(self.config.file_name_pattern, name, re.IGNORECASE) is not None
        except re.error:
            logger.warning("Invalid magnet import file_name_pattern: %s", self.config.file_name_pattern)
            return False

    async def _manual_allowed(self, client: Any, message: Any, chat_id: str) -> bool:
        """手动指令的权限：只认 manual_owner_ids，留空时只认群 creator。

        授权用户名 / 授权用户 ID 只对自动导入生效，不能用来手动触发导入。
        """
        owners = {int(item) for item in self.config.manual_owner_ids}
        try:
            sender_id = int(getattr(message, "sender_id", 0) or 0)
        except (TypeError, ValueError):
            sender_id = 0
        if owners:
            return sender_id in owners
        try:
            permissions = await client.get_permissions(int(chat_id), sender_id)
        except Exception:
            return False
        return bool(getattr(permissions, "is_creator", False))

    async def _sender_matches(self, message: Any) -> bool:
        ids = {str(item).strip() for item in self.config.sender_ids if str(item).strip()}
        names = {item.lstrip("@").lower() for item in self.config.sender_usernames if item.strip()}
        if str(getattr(message, "sender_id", "")) in ids:
            return True
        if not names:
            return False
        sender = getattr(message, "sender", None)
        if sender is None and hasattr(message, "get_sender"):
            try:
                sender = await message.get_sender()
            except Exception:
                sender = None
        username = str(getattr(sender, "username", "") or "").lower()
        return bool(username) and username in names

    def _resolve(self, value: str) -> Path:
        path = Path(value)
        return path if path.is_absolute() else self.project_root / path

    def _download_dir(self) -> Path:
        return self._resolve(self.config.download_dir)

    def _clean_download_dir(self) -> None:
        directory = self._download_dir()
        if not directory.is_dir():
            return
        for path in directory.iterdir():
            try:
                shutil.rmtree(path) if path.is_dir() else path.unlink()
            except OSError:
                logger.warning("Failed to clean magnet import leftover %s", path, exc_info=True)

    def _load_state(self) -> dict[str, Any]:
        path = self._resolve(self.config.state_store)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"processed": {}, "history": [], "imported": 0}
        if not isinstance(data, dict) or not isinstance(data.get("processed"), dict):
            return {"processed": {}, "history": [], "imported": 0}
        if not isinstance(data.get("history"), list):
            history = [
                row.copy() for row in data["processed"].values() if isinstance(row, dict)
            ]
            last = data.get("last")
            if isinstance(last, dict) and last.get("status") in {"imported", "skipped", "failed", "cancelled"}:
                if history and all(history[-1].get(field) == last.get(field) for field in ("file", "status", "at")):
                    history[-1].update(last)
                else:
                    history.append(last.copy())
            data["history"] = history[-_STATE_LIMIT:]
        return data

    def _save_state(self) -> None:
        try:
            with self._state_lock:
                write_json_atomic(self._resolve(self.config.state_store), self._state)
        except OSError:
            logger.warning("Failed to save magnet import state", exc_info=True)

    def import_history(self) -> list[dict[str, Any]]:
        with self._state_lock:
            return list(reversed(self._state["history"]))

    def update_import_history(self, action: str) -> None:
        with self._state_lock:
            state = dict(self._state)
            if action == "reset-dedup":
                state["processed"] = {}
            elif action == "clear":
                state["history"] = []
                state.pop("last", None)
            else:
                raise ValueError("未知的导入记录操作。")
            write_json_atomic(self._resolve(self.config.state_store), state)
            self._state = state
            self.card.metrics = self._metrics()

    def _metrics(self) -> dict[str, Any]:
        with self._state_lock:
            monitor = self._personal_monitor if self.config.monitor_account == "personal" else self._primary_telegram
            history = self._state["history"]
            latest = history[-1] if history else {}
            return {
                "imported": int(self._state.get("imported", 0)),
                "denied": int(self._state.get("denied", 0)),
                "last": dict(self._state.get("last") or {}),
                "last_result": {key: latest[key] for key in ("at", "file", "status") if key in latest},
                "monitor_connected": bool(monitor and monitor.connected),
                "monitor_detail": self._monitor_detail if self.config.monitor_account == "personal" else "",
            }

    def _note_denied(self, message: Any) -> None:
        """静默拦截非授权用户的指令：群里不发言，只在后台计数并留一行日志。"""
        with self._state_lock:
            self._state["denied"] = int(self._state.get("denied", 0)) + 1
            self.card.metrics = self._metrics()
        logger.info(
            "Magnet import ignored unauthorized command: chat_id=%s sender_id=%s message_id=%s text=%s",
            getattr(message, "chat_id", ""),
            getattr(message, "sender_id", ""),
            getattr(message, "id", ""),
            str(getattr(message, "raw_text", "") or "")[:40],
        )
        self._save_state()

    def _set_last(self, name: str, status: str, detail: str) -> None:
        last = {"file": name, "status": status, "detail": detail, "at": _now_beijing()}
        with self._state_lock:
            self._state["last"] = last
            self.card.metrics = self._metrics()
        if status not in {"downloading", "importing"}:
            self._save_state()

    def _record(
        self, key: str, name: str, status: str, detail: str, message: Any, command: Any,
        *, counts: dict[str, Any] | None = None,
    ) -> None:
        last = {"file": name, "status": status, "detail": detail, "at": _now_beijing()}
        sender = getattr(message, "sender", None)
        sender_name = " ".join(filter(None, (getattr(sender, "first_name", None), getattr(sender, "last_name", None))))
        entry = {
            **last,
            "source": "manual" if command is not None else "automatic",
            "sender_name": sender_name or getattr(sender, "title", "") or "",
            "sender_username": getattr(sender, "username", "") or "",
            "sender_id": getattr(message, "sender_id", None),
        }
        if counts is not None:
            entry["counts"] = counts
        with self._state_lock:
            if status in {"imported", "skipped"}:
                processed = self._state["processed"]
                processed[key] = {"file": name, "status": status, "at": last["at"]}
                while len(processed) > _STATE_LIMIT:
                    processed.pop(next(iter(processed)))
            if status == "imported":
                self._state["imported"] = int(self._state.get("imported", 0)) + 1
            self._state["history"].append(entry)
            del self._state["history"][:-_STATE_LIMIT]
            self._state["last"] = last
            self.card.metrics = self._metrics()
            self._save_state()


def _now_beijing() -> str:
    return datetime.now(_BEIJING).strftime("%Y-%m-%d %H:%M:%S")


async def _refetch(client: Any, message: Any) -> Any:
    if not hasattr(client, "get_messages"):
        return message
    return await client.get_messages(message.chat_id, ids=message.id)


def _safe_name(name: str) -> str:
    cleaned = re.sub(r"[^\w.\-]+", "_", name).strip("._")
    return cleaned[:120] or "data.csv"
