from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
import threading
import time
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from .admin import AdminServer
from .config import AIProviderConfig, AppConfig, network_env_names, telegram_env_names
from .jobs import ChatHistoryBackfillJob
from .logging_setup import RecentLogBuffer, configure_logging
from .modules import ModuleRegistry, create_default_registry
from .persistence import ChatHistoryStore
from .runtime import RuntimeMetrics, app_version_info, ensure_runtime_dirs, system_snapshot
from .telegram import TelegramAdapter
from .usage import build_ai_usage_stats
from .shared import netproxy
from .shared.checkin_sender import PersonalCheckinSender
from .shared.session_login import SessionLoginManager
from .shared.tgcheck import check_api_credentials, check_bot_token, check_formats

logger = logging.getLogger(__name__)


_LOGIN_ERROR_HINTS = (
    ("PhoneNumberInvalidError", "手机号无效，检查国家码和号码本身"),
    ("PhoneNumberBannedError", "这个手机号已被 Telegram 封禁"),
    ("PhoneNumberUnoccupiedError", "这个手机号没有注册 Telegram"),
    ("PhoneCodeInvalidError", "验证码不对，重新输一次；多次错误需要重新发码"),
    ("PhoneCodeExpiredError", "验证码过期了，重新点「发送验证码」"),
    ("PasswordHashInvalidError", "两步验证密码不对"),
    ("ApiIdInvalidError", "api_id/api_hash 无效，先在上面填好正确的凭证"),
    ("SessionPasswordNeededError", "这个账号开了两步验证，请在「两步验证密码」里填密码"),
)


def _login_error_text(detail: str) -> str:
    """把 Telethon 的异常名翻成面板上能直接照做的话。"""
    if "FloodWait" in detail:
        seconds = 0
        for token in detail.replace("(", " ").replace(")", " ").split():
            if token.isdigit():
                seconds = int(token)
                break
        if seconds >= 3600:
            wait = f"{seconds / 3600:.1f} 小时"
        elif seconds >= 60:
            wait = f"{max(1, seconds // 60)} 分钟"
        else:
            wait = f"{seconds} 秒"
        return f"Telegram 要求等待 {wait} 才能再请求验证码（短时间请求太多次）。等待期间可以直接用已经登录好的会话，或改天再登录"
    for name, text in _LOGIN_ERROR_HINTS:
        if name in detail:
            return text
    return detail


class TelegramBotApplication:
    def __init__(self, config: AppConfig, config_path: Path) -> None:
        self.config = config
        self.config_path = config_path
        netproxy.configure(config.network)
        self.project_root = Path(__file__).resolve().parents[1]
        self.metrics = RuntimeMetrics()
        self.chat_history = ChatHistoryStore(config.chat_history, self.project_root)
        self.modules: ModuleRegistry = create_default_registry(config, self.project_root, self.chat_history)
        self.recent_logs: RecentLogBuffer = RecentLogBuffer()
        self.telegram = TelegramAdapter(config.telegram, self.project_root, self._on_telegram_message)
        self.session_login = SessionLoginManager(self._sessions_dir())
        self.chat_history_backfill = ChatHistoryBackfillJob(
            config.chat_history,
            config.telegram,
            self.telegram,
            self.chat_history,
        )
        checkin = self.modules.get("checkin")
        self.checkin_sender = PersonalCheckinSender(
            config.telegram, config.checkin, self.project_root, self.telegram.send_message
        )
        if checkin is not None and hasattr(checkin, "set_sender"):
            checkin.set_sender(self.checkin_sender)
        magnet_import = self.modules.get("magnet_import")
        if magnet_import is not None and hasattr(magnet_import, "set_telegram_adapter"):
            magnet_import.set_telegram_adapter(self.telegram)
        exporter = self.modules.get("magnet_export")
        if exporter is not None and hasattr(exporter, "set_sender"):
            exporter.set_sender(self.telegram.send_group_file)
        self.admin = AdminServer(self)
        self.loop: asyncio.AbstractEventLoop | None = None
        self.service_state = "starting"
        self.dashboard_history: list[dict[str, float]] = []
        self._dashboard_lock = threading.Lock()
        self._service_lock: asyncio.Lock | None = None

    def _get_service_lock(self) -> asyncio.Lock:
        lock = getattr(self, "_service_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._service_lock = lock
        return lock

    def _schedule_coro(self, coro: Any, label: str) -> None:
        if not self.loop:
            coro.close()
            return
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)

        def _on_done(done_future: Any) -> None:
            try:
                done_future.result()
            except Exception:
                logger.exception("Background action failed: %s", label)

        future.add_done_callback(_on_done)

    async def run_forever(self) -> None:
        self.loop = asyncio.get_running_loop()
        self._install_signal_handlers()
        ensure_runtime_dirs(
            self.project_root,
            [
                self.config.runtime.data_dir,
                self.config.runtime.tmp_dir,
                self.config.telegram.session_dir,
                self.config.logs.dir,
            ],
        )
        self.recent_logs = configure_logging(self.config.logs, self.project_root)
        logger.info("Starting %s %s", self.config.project_name, self.config.version)
        self.admin.start()
        await self.start_service()
        stop_event = asyncio.Event()
        self._stop_event = stop_event
        await stop_event.wait()

    async def start_service(self) -> None:
        async with self._get_service_lock():
            self.service_state = "starting"
            await self.telegram.start()
            await self.chat_history_backfill.start()
            await self.modules.start_enabled()
            self.service_state = "running"
            logger.info("Core service started")

    async def stop_service(self) -> None:
        async with self._get_service_lock():
            self.service_state = "stopping"
            await self.chat_history_backfill.stop()
            await self.modules.stop_all()
            await self.checkin_sender.stop()
            await self.telegram.stop()
            self.service_state = "stopped"
            logger.info("Core service stopped")

    async def restart_service(self) -> None:
        await self.stop_service()
        argv = [sys.executable, "-m", "telegram_bot", "--config", str(self.config_path)]
        logger.warning("Replacing the Python process for a full service restart")
        for handler in logging.getLogger().handlers:
            try:
                handler.flush()
            except Exception:
                pass
        chat_history = getattr(self, "chat_history", None)
        if chat_history is not None:
            chat_history.close()
        try:
            os.execv(sys.executable, argv)
        except OSError:
            logger.exception("Full service restart failed; restoring the stopped service")
            if chat_history is not None and hasattr(chat_history, "_closed"):
                chat_history._closed = False
            await self.start_service()
            raise

    async def shutdown(self) -> None:
        await self.stop_service()
        await self.session_login.close()
        self.chat_history.close()
        self.admin.stop()
        if hasattr(self, "_stop_event"):
            self._stop_event.set()

    def request_service_action(self, action: str) -> None:
        if not self.loop:
            return
        mapping = {
            "start": self.start_service,
            "stop": self.stop_service,
            "restart": self.restart_service,
        }
        func = mapping[action]
        self._schedule_coro(func(), f"service:{action}")

    async def _on_telegram_message(self, event: Any) -> None:
        self.metrics.messages_seen += 1
        try:
            await asyncio.to_thread(self.chat_history.record_event, event)
        except Exception:
            logger.exception("Failed to archive monitored Telegram message text")
        try:
            results = await self.modules.dispatch_message(event)
            if results:
                logger.info(
                    "Telegram message module results: %s",
                    ", ".join(f"{result.module_id}={result.status}" for result in results),
                )
            else:
                logger.info("Telegram message matched no enabled module")
            if any(result.status == "handled" for result in results):
                self.metrics.messages_handled += 1
        except Exception:
            self.metrics.failures += 1
            logger.exception("Telegram message dispatch failed")

    def status_snapshot(self) -> dict[str, Any]:
        metrics = self.metrics.snapshot()
        system = system_snapshot(self.project_root, metrics["uptime_seconds"])
        version_info = app_version_info(self.project_root)
        self._record_dashboard_sample(metrics, system)
        return {
            "project": {
                "name": self.config.project_name,
                "version": version_info["display"],
                "app_version": version_info["version"],
                "commit": version_info["commit"],
                "build": version_info["build"],
                "config_path": str(self.config_path),
                "root": str(self.project_root),
            },
            "service": {"state": self.service_state},
            "telegram": self.telegram.status(),
            "chat_history_backfill": self.chat_history_backfill.status(),
            "metrics": metrics,
            "system": system,
            "history": self.dashboard_history,
            "modules": self.modules.cards(),
            "logs": {
                "dir": self.config.logs.dir,
                "file_name": self.config.logs.file_name,
                "max_bytes": self.config.logs.max_bytes,
                "max_files": self.config.logs.max_files,
                "keep_days": self.config.logs.keep_days,
            },
        }

    def _record_dashboard_sample(self, metrics: dict[str, Any], system: dict[str, Any]) -> None:
        stats = system.get("stats", {})
        now = time.time()
        sample = {
            "ts": now,
            "cpu": float(metrics.get("cpu_percent") or 0),
            "memory": float(stats.get("memory_percent") or 0),
            "upload_bytes": float(stats.get("upload_bytes") or 0),
            "download_bytes": float(stats.get("download_bytes") or 0),
        }
        with self._dashboard_lock:
            if self.dashboard_history and now - self.dashboard_history[-1]["ts"] < 1.0:
                return
            self.dashboard_history.append(sample)
            if len(self.dashboard_history) > 720:
                del self.dashboard_history[:-720]

    def ai_snapshot(self) -> dict[str, Any]:
        self._sync_runtime_ai_settings_from_modules()
        return {
            "providers": {
                "reply": self._public_ai_provider(self.config.ai.reply_provider),
                "image": self._public_ai_provider(self.config.ai.image_provider),
            },
            "reply": asdict(self.config.ai.reply),
            "image": asdict(self.config.ai.image),
        }

    def ai_usage_snapshot(self, range_key: str = "today") -> dict[str, Any]:
        data_dir = Path(self.config.runtime.data_dir)
        if not data_dir.is_absolute():
            data_dir = self.project_root / data_dir
        return build_ai_usage_stats(data_dir / "ai_usage.jsonl", range_key)

    def update_ai_config(self, values: dict[str, Any]) -> dict[str, Any]:
        ai = values.get("ai", values)
        if not isinstance(ai, dict):
            return self.ai_snapshot()

        previous_enabled = {
            module_id: bool(module.card.enabled)
            for module_id in ("ai_reply", "ai_image", "ai_decrypt")
            if (module := self.modules.get(module_id)) is not None
        }
        self._sync_runtime_ai_settings_from_modules()
        self._update_provider(self.config.ai.reply_provider, ai.get("reply_provider"))
        self._update_provider(self.config.ai.image_provider, ai.get("image_provider"))
        if isinstance(ai.get("reply"), dict):
            self._update_ai_reply_settings(ai["reply"])
        if isinstance(ai.get("image"), dict):
            self._update_ai_image_settings(ai["image"])
        self._sync_ai_module_cards()
        self._apply_ai_module_runtime_changes(previous_enabled)
        self.config.save(self.config_path)
        logger.info("AI config updated from admin UI")
        return self.ai_snapshot()

    def settings_snapshot(self) -> dict[str, Any]:
        return self.config.public_dict()

    def _user_dialogs(self) -> list[dict[str, Any]] | None:
        """bot 账号无法调用 GetDialogs，退回用采集会话列群。"""
        watcher = self.modules.get("ltx_watch")
        if watcher is None or not hasattr(watcher, "list_dialogs"):
            return None
        future = asyncio.run_coroutine_threadsafe(watcher.list_dialogs(), self.loop)
        try:
            groups = future.result(timeout=60)
        except Exception:  # noqa: BLE001
            logger.exception("用采集会话加载群组失败")
            return None
        selected = {str(item).strip() for item in (self.config.telegram.monitored_groups or []) if str(item).strip()}
        for item in groups:
            targets = {item["id"]}
            if item.get("username"):
                targets.add(item["username"])
                targets.add(f"@{item['username']}")
            item["selected"] = bool(selected & targets)
        return groups

    def _safe_list(self, bot_call: str) -> list[dict[str, Any]]:
        if not self.loop:
            raise RuntimeError("Application loop is not ready")
        try:
            future = asyncio.run_coroutine_threadsafe(getattr(self.telegram, bot_call)(), self.loop)
            return future.result(timeout=30)
        except Exception as exc:  # noqa: BLE001
            logger.warning("bot 账号无法列出会话（%s），改用采集会话", exc)
            groups = self._user_dialogs()
            if groups is None:
                raise RuntimeError(
                    "bot 账号无法列出群组，且没有可用的用户会话：请先在「磁力数据导入(momo专用) → 频道自动采集」里登录采集会话后重试"
                ) from exc
            return groups

    def list_groups(self) -> list[dict[str, Any]]:
        return self._safe_list("list_groups")

    def list_targets(self) -> list[dict[str, Any]]:
        return self._safe_list("list_targets")

    def update_settings(self, values: dict[str, Any]) -> None:
        telegram = values.get("telegram", {})
        if isinstance(telegram, dict):
            tg = self.config.telegram
            candidate = replace(tg)
            groups = telegram.get("monitored_groups")
            if isinstance(groups, list):
                meta = telegram.get("monitored_group_meta")
                self.telegram.update_monitored_groups(
                    groups, meta if isinstance(meta, dict) else None, config=candidate
                )
            if isinstance(telegram.get("monitor_all"), bool):
                candidate.monitor_all = telegram["monitor_all"]
            replace(self.config, telegram=candidate).save(self.config_path)
            tg.__dict__.update(vars(candidate))
        logger.info("Settings updated from admin UI")

    # ------------------------------------------------------------------
    # Telegram 凭证（面板「系统设置 → Telegram 凭证」）
    # ------------------------------------------------------------------
    def telegram_settings_snapshot(self) -> dict[str, Any]:
        tg = self.config.telegram
        status = self.telegram.status()
        return {
            "enabled": bool(tg.enabled),
            "api_id": tg.api_id,
            "has_api_hash": bool(tg.api_hash),
            "has_bot_token": bool(tg.bot_token),
            "session_name": tg.session_name,
            "connected": bool(status.get("connected")),
            "bot_username": str(status.get("username") or ""),
            "last_error": str(status.get("last_error") or ""),
            "env_override": telegram_env_names(),
        }

    def update_telegram_settings(self, values: dict[str, Any]) -> dict[str, Any]:
        telegram = values.get("telegram")
        if not isinstance(telegram, dict):
            telegram = values if isinstance(values, dict) else {}
        current = self.config.telegram
        tg = replace(current)
        changed: list[str] = []

        if "api_id" in telegram:
            raw = str(telegram.get("api_id") or "").strip()
            if raw:
                if not raw.isdigit():
                    raise ValueError("api_id 必须是数字")
                api_id = int(raw)
                if api_id != tg.api_id:
                    tg.api_id = api_id
                    changed.append("api_id")
        for field, label in (("api_hash", "api_hash"), ("bot_token", "bot_token")):
            if field not in telegram:
                continue
            value = str(telegram.get(field) or "").strip()
            if not value or "***" in value:
                continue
            if value != getattr(tg, field):
                setattr(tg, field, value)
                changed.append(label)
        if "enabled" in telegram:
            enabled = bool(telegram.get("enabled"))
            if enabled != tg.enabled:
                tg.enabled = enabled
                changed.append("enabled")

        if not changed:
            return {**self.telegram_settings_snapshot(), "changed": [], "restarting": False}

        replace(self.config, telegram=tg).save(self.config_path)
        current.__dict__.update(vars(tg))
        restarting = any(item in changed for item in ("api_id", "api_hash", "bot_token", "enabled"))
        if restarting:
            self._schedule_telegram_restart()
        logger.info("Telegram 凭证由面板更新：changed=%s restart=%s", changed, restarting)
        return {**self.telegram_settings_snapshot(), "changed": changed, "restarting": restarting}

    def test_telegram_settings(self, values: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = values if isinstance(values, dict) else {}
        telegram = payload.get("telegram")
        if not isinstance(telegram, dict):
            telegram = payload
        tg = self.config.telegram

        api_id: object = telegram.get("api_id") or tg.api_id
        api_hash = str(telegram.get("api_hash") or "").strip()
        if not api_hash or "***" in api_hash:
            api_hash = tg.api_hash
        bot_token = str(telegram.get("bot_token") or "").strip()
        if not bot_token or "***" in bot_token:
            bot_token = tg.bot_token

        checks: list[dict[str, object]] = []
        format_checks = check_formats(api_id, api_hash, bot_token)
        checks.extend(format_checks)
        if all(bool(item.get("ok")) for item in format_checks):
            # 格式都对才值得发网络请求，避免拿明显不对的凭证去连 Telegram
            checks.append(check_bot_token(bot_token))
            checks.append(check_api_credentials(api_id, api_hash))
        return {
            "ok": all(bool(item.get("ok")) for item in checks),
            "checks": checks,
            "connected": bool(self.telegram.connected),
            "bot_username": str(self.telegram.username or ""),
        }

    # ------------------------------------------------------------------
    # 出网代理（面板「系统设置 → 网络代理」）
    # ------------------------------------------------------------------
    def network_settings_snapshot(self) -> dict[str, Any]:
        net = self.config.network
        return {
            "enabled": bool(net.enabled),
            "proxy": netproxy.mask_proxy_url(net.proxy_url) if net.proxy_url else "",
            "has_proxy": bool(net.proxy_url),
            "no_proxy": list(net.no_proxy),
            "proxy_for_telegram": bool(net.proxy_for_telegram),
            "proxy_for_web": bool(net.proxy_for_web),
            "active": bool(net.active()),
            "env_override": network_env_names(),
        }

    def update_network_settings(self, values: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = values if isinstance(values, dict) else {}
        if isinstance(payload.get("network"), dict):
            payload = payload["network"]
        current = self.config.network
        net = replace(current)
        changed: list[str] = []

        raw_url = str(payload.get("proxy_url") or "").strip()
        if raw_url and "***" not in raw_url and raw_url != net.proxy_url:
            if netproxy.parse_proxy_url(raw_url) is None:
                raise ValueError("代理地址无法解析，例：http://127.0.0.1:7890 或 socks5://user:pass@host:1080")
            net.proxy_url = raw_url
            changed.append("proxy_url")

        for field in ("enabled", "proxy_for_telegram", "proxy_for_web"):
            if field in payload:
                value = bool(payload.get(field))
                if value != getattr(net, field):
                    setattr(net, field, value)
                    changed.append(field)

        if "no_proxy" in payload:
            raw = payload.get("no_proxy")
            if isinstance(raw, list):
                items = [str(item).strip() for item in raw if str(item).strip()]
            else:
                items = [line.strip() for line in str(raw).replace(",", "\n").splitlines() if line.strip()]
            if items != list(net.no_proxy):
                net.no_proxy = items
                changed.append("no_proxy")

        if not changed:
            return {**self.network_settings_snapshot(), "changed": [], "restarting": False}

        restarting = netproxy.telegram_proxy_route(current) != netproxy.telegram_proxy_route(net)
        replace(self.config, network=net).save(self.config_path)
        self.config.network = net
        netproxy.configure(net)
        if restarting:
            # 代理变了旧连接还挂在老出口上，重连一次
            self._schedule_telegram_restart()
        logger.info("代理设置由面板更新：changed=%s 生效=%s", changed, net.active())
        return {**self.network_settings_snapshot(), "changed": changed, "restarting": restarting}

    def test_network_proxy(self, values: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = values if isinstance(values, dict) else {}
        url = str(payload.get("proxy_url") or "").strip()
        if not url or "***" in url:
            url = self.config.network.proxy_url
        if not url:
            return {"ok": False, "error": "还没填代理地址"}
        return netproxy.test_proxy(url)

    # ------------------------------------------------------------------
    # 用户会话登录（面板「系统设置 → 用户会话」）
    # ------------------------------------------------------------------
    def _sessions_dir(self) -> Path:
        directory = Path(self.config.telegram.session_dir)
        if not directory.is_absolute():
            directory = self.project_root / directory
        return directory

    def _sessions_in_use(self) -> list[str]:
        used: list[str] = []
        ltx = self.modules.get("ltx_watch")
        client = getattr(ltx, "_client", None) if ltx is not None else None
        if client is not None and getattr(client, "is_connected", lambda: False)():
            used.append(str(getattr(ltx.config, "session_name", "ltx_user")))
        return used

    def session_login_state(self, *, identify: bool = False) -> dict[str, Any]:
        telegram = self.config.telegram
        if identify and self.loop and self.loop.is_running() and telegram.api_id and telegram.api_hash:
            future = asyncio.run_coroutine_threadsafe(
                self.session_login.identify_sessions(telegram.api_id, telegram.api_hash), self.loop
            )
            try:
                future.result(timeout=8.0)
            except TimeoutError:
                future.cancel()
            except Exception:
                logger.debug("Could not identify saved Telegram sessions", exc_info=True)
        state = self.session_login.state()
        state["in_use"] = self._sessions_in_use()
        state["api_ready"] = bool(self.config.telegram.api_id and self.config.telegram.api_hash)
        return state

    def start_session_login(self, values: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = values if isinstance(values, dict) else {}
        phone = str(payload.get("phone") or "")
        name = str(payload.get("session_name") or "ltx_user")
        api_id = int(self.config.telegram.api_id or 0)
        api_hash = str(self.config.telegram.api_hash or "")
        return self._run_login_action(
            lambda: self.session_login.send_code(phone=phone, session_name=name, api_id=api_id, api_hash=api_hash),
            timeout=90.0,
        )

    def submit_session_code(self, values: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = values if isinstance(values, dict) else {}
        ticket = str(payload.get("ticket") or "")
        code = str(payload.get("code") or "")
        return self._run_login_action(
            lambda: self.session_login.sign_in(ticket=ticket, code=code),
            timeout=90.0,
        )

    def submit_session_password(self, values: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = values if isinstance(values, dict) else {}
        ticket = str(payload.get("ticket") or "")
        password = str(payload.get("password") or "")
        return self._run_login_action(
            lambda: self.session_login.check_password(ticket=ticket, password=password),
            timeout=90.0,
        )

    def cancel_session_login(self, values: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = values if isinstance(values, dict) else {}
        ticket = str(payload.get("ticket") or "")
        return self._run_login_action(lambda: self.session_login.cancel(ticket=ticket), timeout=30.0)

    def _run_login_action(self, factory: Any, *, timeout: float) -> dict[str, Any]:
        if not self.loop:
            return {"ok": False, "error": "服务未在运行，无法登录会话"}
        future = asyncio.run_coroutine_threadsafe(factory(), self.loop)
        try:
            result = future.result(timeout=timeout)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 - 登录失败要把原因原样回给面板
            detail = f"{type(exc).__name__}: {exc}"
            if "database is locked" in detail:
                detail = "这个会话文件正被占用（采集或签到正在用），请先在对应模块里关掉开关再登录"
            else:
                detail = _login_error_text(detail)
            logger.warning("用户会话登录失败: %s", detail)
            return {"ok": False, "error": detail[:300]}
        result = dict(result) if isinstance(result, dict) else {"ok": True, "detail": result}
        if result.get("stage") == "done" and result.get("session_name") == self.config.magnet_import.monitor_session_name:
            importer = self.modules.get("magnet_import")
            if importer is not None and self.config.magnet_import.monitor_account == "personal":
                self._schedule_coro(importer.refresh_personal_monitor(force=True), "magnet-import:session-login")
        result.update({k: v for k, v in self.session_login_state().items() if k in ("sessions", "pending")})
        return result

    def _schedule_telegram_restart(self) -> None:
        if not self.loop:
            self.telegram.last_error = "凭证已保存，但事件循环未就绪，请重启容器使其生效"
            logger.warning("事件循环未就绪，跳过 Telegram 适配器重启")
            return
        self._schedule_coro(self._restart_telegram(), "telegram:restart")

    async def _restart_telegram(self) -> None:
        if self.service_state in {"stopping", "stopped"}:
            return
        try:
            await self.telegram.reconnect()
            logger.info(
                "Telegram 适配器已按新凭证重连：connected=%s user=%s",
                self.telegram.connected,
                self.telegram.username or "-",
            )
        except Exception as exc:  # noqa: BLE001
            self.telegram.last_error = f"按新凭证重连失败：{exc}"
            logger.exception("按新凭证重启 Telegram 适配器失败")
        importer = self.modules.get("magnet_import")
        if importer is not None:
            await importer.refresh_personal_monitor(force=True)

    def run_module_action(
        self,
        module_id: str,
        action: str,
        timeout: float = 25.0,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """在服务线程里执行模块的异步动作（例如发送测试通知、立即签到）。"""
        module = self.modules.get(module_id)
        handler = getattr(module, action, None) if module is not None else None
        if handler is None:
            return {"ok": False, "error": f"模块 {module_id} 不支持动作 {action}"}
        if not self.loop or self.service_state != "running":
            return {"ok": False, "error": "服务未在运行，无法执行"}
        args: tuple[Any, ...] = ()
        if action in ("run_site", "run_now"):
            site_id = str((body or {}).get("site_id") or (body or {}).get("id") or "").strip()
            if not site_id:
                return {"ok": False, "error": "缺少 site_id"}
            args = (site_id,)
            timeout = max(timeout, 120.0)
        future = asyncio.run_coroutine_threadsafe(handler(*args), self.loop)
        try:
            result = future.result(timeout=timeout)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:200]}
        return result if isinstance(result, dict) else {"ok": True, "result": result}

    def update_module(self, module_id: str, values: dict[str, Any]) -> dict[str, Any] | None:
        module = self.modules.get(module_id)
        if module is None:
            return None

        if "config" in values and isinstance(values["config"], dict):
            module.update_config(values["config"])
            if module_id == "red_packet" and hasattr(module, "config"):
                self.config.red_packet = module.config
            if module_id == "send_red_packet" and hasattr(module, "config"):
                self.config.send_red_packet = module.config
            if module_id == "ai_decrypt" and hasattr(module, "config"):
                self.config.ai_decrypt = module.config
            if module_id == "gif" and hasattr(module, "config"):
                self.config.gif = module.config
            if module_id == "checkin" and hasattr(module, "config"):
                self.config.checkin = module.config
            if module_id == "auto_forward" and hasattr(module, "config"):
                self.config.auto_forward = module.config
            if module_id == "word_cloud" and hasattr(module, "config"):
                self.config.word_cloud = module.config
            if module_id == "user_profile" and hasattr(module, "config"):
                self.config.user_profile = module.config
            if module_id == "quote" and hasattr(module, "config"):
                self.config.quote = module.config
            if module_id == "chat_games" and hasattr(module, "config"):
                self.config.chat_games = module.config
            if module_id == "magnet_import" and hasattr(module, "config"):
                self.config.magnet_import = module.config
                watcher = self.modules.get("ltx_watch")
                if watcher is not None and hasattr(watcher, "magnet"):
                    # 采集模块复用 momo 连接信息，避免两处配置不同步
                    watcher.magnet = module.config
                exporter = self.modules.get("magnet_export")
                if exporter is not None and hasattr(exporter, "magnet"):
                    exporter.magnet = module.config
            if module_id == "magnet_export" and hasattr(module, "config"):
                self.config.magnet_export = module.config
            if module_id == "ltx_watch" and hasattr(module, "config"):
                self.config.ltx_watch = module.config
            if module_id == "site_checkin" and hasattr(module, "config"):
                self.config.site_checkin = module.config

        if "enabled" in values:
            enabled = bool(values["enabled"])
            if hasattr(self.config.modules, module_id):
                setattr(self.config.modules, module_id, enabled)
            if module_id == "ai_reply":
                self.config.ai.reply_provider.enabled = enabled
            elif module_id == "ai_image":
                self.config.ai.image_provider.enabled = enabled

        self.config.save(self.config_path)
        if "enabled" in values:
            module.card.enabled = enabled
            if self.loop and self.service_state == "running":
                action = module.start if enabled else module.stop
                self._schedule_coro(action(), f"module:{module_id}:{'start' if enabled else 'stop'}")
        elif module_id == "magnet_import" and self.loop and self.service_state == "running" and module.card.enabled:
            self._schedule_coro(module.refresh_personal_monitor(), "magnet-import:settings")
        logger.info("Module updated: %s", module_id)
        return module.card.public_dict()

    def _public_ai_provider(self, provider: AIProviderConfig) -> dict[str, Any]:
        data = asdict(provider)
        data["has_api_key"] = bool(provider.api_key)
        data["api_key"] = ""
        return data

    def _update_provider(self, provider: AIProviderConfig, values: Any) -> None:
        if not isinstance(values, dict):
            return
        for key in ("name", "provider_type", "base_url", "model"):
            if key in values:
                setattr(provider, key, str(values.get(key) or ""))
        if "enabled" in values:
            provider.enabled = bool(values["enabled"])
        if "api_key" in values and str(values.get("api_key") or "").strip():
            provider.api_key = str(values["api_key"]).strip()

    def _sync_ai_module_cards(self) -> None:
        self.config.modules.ai_reply = self.config.ai.reply_provider.enabled
        self.config.modules.ai_image = self.config.ai.image_provider.enabled
        reply = self.modules.get("ai_reply")
        if reply:
            reply.card.enabled = self.config.ai.reply_provider.enabled
            if hasattr(reply, "update_config"):
                reply.update_config({"reply": asdict(self.config.ai.reply)})
            reply.card.config.update(
                {
                    "provider": self.config.ai.reply_provider.name,
                    "provider_type": self.config.ai.reply_provider.provider_type,
                    "model": self.config.ai.reply_provider.model,
                    "base_url": self.config.ai.reply_provider.base_url,
                    "reply": asdict(self.config.ai.reply),
                }
            )
            if hasattr(reply, "_sync_card_config"):
                reply._sync_card_config()
        image = self.modules.get("ai_image")
        if image:
            image.card.enabled = self.config.ai.image_provider.enabled
            if hasattr(image, "update_config"):
                image.update_config({"image": asdict(self.config.ai.image)})
            image.card.config.update(
                {
                    "provider": self.config.ai.image_provider.name,
                    "provider_type": self.config.ai.image_provider.provider_type,
                    "model": self.config.ai.image_provider.model,
                    "base_url": self.config.ai.image_provider.base_url,
                    "image": asdict(self.config.ai.image),
                }
            )
            if hasattr(image, "_sync_card_config"):
                image._sync_card_config()
        decrypt = self.modules.get("ai_decrypt")
        if decrypt and hasattr(decrypt, "_sync_card_config"):
            decrypt._sync_card_config()

    def _sync_runtime_ai_settings_from_modules(self) -> None:
        image = self.modules.get("ai_image")
        if image and hasattr(image, "reload_runtime_settings"):
            image.reload_runtime_settings()

    def _update_ai_reply_settings(self, values: dict[str, Any]) -> None:
        for key in ("system_prompt", "reasoning_effort", "text_verbosity", "image_detail", "settings_store"):
            if key in values:
                setattr(self.config.ai.reply, key, str(values.get(key) or ""))
        for key in ("command_prefixes", "wake_words", "reply_triggers", "message_info_command_prefixes"):
            if isinstance(values.get(key), list):
                setattr(self.config.ai.reply, key, [str(item).strip() for item in values[key] if str(item).strip()])
        for key in ("context_limit", "max_tokens"):
            if key in values:
                setattr(self.config.ai.reply, key, int(values.get(key) or 0))
        for key in ("timeout_seconds", "temperature"):
            if key in values:
                setattr(self.config.ai.reply, key, float(values.get(key) or 0))
        for key in ("reasoning_summary", "web_search", "message_info_enabled"):
            if key in values:
                setattr(self.config.ai.reply, key, bool(values[key]))

    def _update_ai_image_settings(self, values: dict[str, Any]) -> None:
        for key in ("size", "ratio", "quality", "send_mode", "output_dir", "settings_store"):
            if key in values:
                setattr(self.config.ai.image, key, str(values.get(key) or ""))
        for key in ("command_prefixes", "size_commands", "ratio_commands", "send_mode_commands", "model_commands"):
            if isinstance(values.get(key), list):
                setattr(self.config.ai.image, key, [str(item).strip() for item in values[key] if str(item).strip()])
        if "timeout_seconds" in values:
            self.config.ai.image.timeout_seconds = float(values.get("timeout_seconds") or 0)

    def _apply_ai_module_runtime_changes(self, previous_enabled: dict[str, bool]) -> None:
        if not self.loop or self.service_state != "running":
            return
        for module_id, was_enabled in previous_enabled.items():
            module = self.modules.get(module_id)
            if module is None or bool(module.card.enabled) == was_enabled:
                continue
            action = module.start if module.card.enabled else module.stop
            self._schedule_coro(action(), f"ai_module:{module_id}:{'start' if module.card.enabled else 'stop'}")

    def _install_signal_handlers(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (getattr(signal, "SIGTERM", None), getattr(signal, "SIGINT", None)):
            if sig is None:
                continue
            try:
                loop.add_signal_handler(sig, lambda: asyncio.create_task(self.shutdown()))
            except NotImplementedError:
                pass
