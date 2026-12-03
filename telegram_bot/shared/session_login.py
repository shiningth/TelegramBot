"""面板内登录 Telegram 用户会话（采集/签到用的个人账号）。

负责保存 Telegram 登录会话和核对已保存会话的账号类型。
调用方负责把异步操作调度到主事件循环。
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from os import stat_result

from pathlib import Path
from typing import Any

from telegram_bot.shared import netproxy
from telegram_bot.telegram.client import probe_session_account_type

logger = logging.getLogger(__name__)

_NAME_RE = re.compile(r"^[A-Za-z0-9_\-]{1,40}$")

_STAGE_LABELS = {
    "code_sent": "等待验证码",
    "password_needed": "等待两步验证密码",
    "done": "登录完成",
    "failed": "登录失败",
}


def _delivery_hint(sent_type: str) -> str:
    mapping = {
        "SentCodeTypeApp": "已发送到你的 Telegram App：打开和「Telegram」官方账号（头像带盾牌）的对话，顶部就是登录码，不是短信。",
        "SentCodeTypeSms": "已用短信发送，请查看手机短信。",
        "SentCodeTypeCall": "会用电话播报验证码，请注意接听。",
        "SentCodeTypeFlashCall": "会闪呼你的手机号，来电号码里包含验证码。",
        "SentCodeTypeFragmentSms": "验证码由 Fragment 发送，请查看 Fragment 绑定的手机。",
    }
    return mapping.get(sent_type, f"验证码已发送（{sent_type}）。")


def normalize_phone(raw: str) -> str:
    phone = re.sub(r"[\s\-()]", "", str(raw or ""))
    if not phone:
        raise ValueError("请填写手机号（含国家码，例如 +8613800138000）")
    if not phone.startswith("+"):
        if phone.startswith("00"):
            phone = "+" + phone[2:]
        elif phone.isdigit() and len(phone) == 11 and phone.startswith("1"):
            phone = "+86" + phone
        else:
            raise ValueError("手机号要带国家码，例如 +8613800138000")
    if not re.fullmatch(r"\+\d{6,15}", phone):
        raise ValueError("手机号格式不对，例如 +8613800138000")
    return phone


def safe_session_name(raw: str) -> str:
    name = str(raw or "").strip()
    if not name:
        raise ValueError("请填写会话名（例如 ltx_user）")
    if not _NAME_RE.match(name) or ".." in name:
        raise ValueError("会话名只能用字母、数字、下划线、短横线")
    return name


def mask_phone(phone: str) -> str:
    if len(phone) <= 6:
        return phone
    return f"{phone[:4]}****{phone[-2:]}"


@dataclass(frozen=True)
class _SessionIdentity:
    file_key: tuple[int, int]
    account_type: str
    expires_at: float


class SessionLoginManager:
    """内存里维护若干条「登录中」的会话，成功后落盘为 <sessions_dir>/<name>.session。"""

    def __init__(self, sessions_dir: Path, *, ticket_ttl: float = 600.0) -> None:
        self.sessions_dir = Path(sessions_dir)
        self.ticket_ttl = ticket_ttl
        self._tickets: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._identity_lock = asyncio.Lock()
        self._identities: dict[str, _SessionIdentity] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    # ------------------------------------------------------------------ 视图
    def _session_files(self) -> Iterator[tuple[Path, stat_result]]:
        for path in sorted(self.sessions_dir.glob("*.session")):
            if "." in path.stem:
                # 登录中的临时文件 <name>.<ticket>.session，还不算已登录会话
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            yield path, stat

    def _cached_account_type(self, path: Path, stat: stat_result) -> str | None:
        with self._lock:
            saved = self._identities.get(path.name)
        if saved and saved.file_key == (stat.st_dev, stat.st_ino) and saved.expires_at > time.monotonic():
            return saved.account_type
        return None

    def _remember_account_type(self, path: Path, stat: stat_result, account_type: str) -> None:
        expiry = time.monotonic() + (30 if account_type == "unknown" else 600)
        with self._lock:
            self._identities[path.name] = _SessionIdentity((stat.st_dev, stat.st_ino), account_type, expiry)

    async def identify_sessions(self, api_id: int, api_hash: str) -> None:
        async with self._identity_lock:
            concurrency = asyncio.Semaphore(4)

            async def check(path: Path, stat: stat_result) -> None:
                async with concurrency:
                    account_type = await probe_session_account_type(path, api_id, api_hash)
                    self._remember_account_type(path, stat, account_type)

            await asyncio.gather(*(
                check(path, stat) for path, stat in self._session_files()
                if self._cached_account_type(path, stat) is None
            ))

    def sessions(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for path, stat in self._session_files():
            rows.append(
                {
                    "name": path.stem,
                    "size": stat.st_size,
                    "modified": time.strftime("%Y-%m-%d %H:%M", time.localtime(stat.st_mtime)),
                    "account_type": self._cached_account_type(path, stat) or "unknown",
                }
            )
        return rows

    def state(self) -> dict[str, Any]:
        self._prune()
        with self._lock:
            pending = [
                {
                    "ticket": ticket["ticket"],
                    "phone": mask_phone(ticket["phone"]),
                    "session_name": ticket["session_name"],
                    "stage": ticket["stage"],
                    "stage_label": _STAGE_LABELS.get(ticket["stage"], ticket["stage"]),
                    "detail": ticket["detail"],
                }
                for ticket in self._tickets.values()
            ]
        return {
            "ok": True,
            "sessions": self.sessions(),
            "sessions_dir": str(self.sessions_dir),
            "pending": pending,
        }

    # ------------------------------------------------------------------ 动作
    async def send_code(self, *, phone: str, session_name: str, api_id: int, api_hash: str) -> dict[str, Any]:
        from telethon import TelegramClient

        self._loop = asyncio.get_running_loop()
        self._prune()
        if not api_id or not api_hash:
            raise ValueError("请先在上面填好 api_id 与 api_hash（并保存），再来登录用户会话")
        number = normalize_phone(phone)
        name = safe_session_name(session_name)
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        # 先写到临时文件，登录成功才改成正式名字：失败时不会留下「看起来已登录」的会话
        ticket = uuid.uuid4().hex[:12]
        tmp_path = self.sessions_dir / f"{name}.{ticket}.session"
        final_path = self.sessions_dir / f"{name}.session"
        client = TelegramClient(str(tmp_path), int(api_id), api_hash, proxy=netproxy.telethon_proxy())
        try:
            await client.connect()
            sent = await client.send_code_request(number)
        except Exception:
            await _safe_disconnect(client)
            _unlink(tmp_path)
            raise
        detail = _delivery_hint(type(sent.type).__name__)
        with self._lock:
            self._tickets[ticket] = {
                "ticket": ticket,
                "phone": number,
                "session_name": name,
                "stage": "code_sent",
                "detail": detail,
                "phone_code_hash": sent.phone_code_hash,
                "client": client,
                "tmp_path": tmp_path,
                "final_path": final_path,
                "created_at": time.time(),
            }
        logger.info("用户会话登录：已向 %s 发送验证码（session=%s ticket=%s）", mask_phone(number), name, ticket)
        return {"ok": True, "ticket": ticket, "stage": "code_sent", "detail": detail}

    async def sign_in(self, *, ticket: str, code: str) -> dict[str, Any]:
        from telethon.errors import SessionPasswordNeededError

        self._loop = asyncio.get_running_loop()
        entry = self._require(ticket)
        value = str(code or "").strip().replace(" ", "")
        if not value:
            raise ValueError("请填写验证码")
        client = entry["client"]
        try:
            await client.sign_in(phone=entry["phone"], code=value, phone_code_hash=entry["phone_code_hash"])
        except SessionPasswordNeededError:
            with self._lock:
                entry["stage"] = "password_needed"
                entry["detail"] = "这个账号开了两步验证，请输入两步验证密码。"
            return {"ok": False, "ticket": ticket, "stage": "password_needed", "detail": entry["detail"]}
        me = await self._finish(entry)
        return {"ok": True, "ticket": ticket, "stage": "done", "session_name": entry["session_name"], "detail": f"已登录：{me}"}

    async def check_password(self, *, ticket: str, password: str) -> dict[str, Any]:
        self._loop = asyncio.get_running_loop()
        entry = self._require(ticket)
        value = str(password or "")
        if not value:
            raise ValueError("请填写两步验证密码")
        await entry["client"].sign_in(password=value)
        me = await self._finish(entry)
        return {"ok": True, "ticket": ticket, "stage": "done", "session_name": entry["session_name"], "detail": f"已登录：{me}"}

    async def cancel(self, *, ticket: str) -> dict[str, Any]:
        with self._lock:
            entry = self._tickets.pop(str(ticket or "").strip(), None)
        if entry is None:
            return {"ok": True, "detail": "没有这条登录请求"}
        await _safe_disconnect(entry["client"])
        _unlink(entry.get("tmp_path"))
        return {"ok": True, "detail": "已取消"}

    async def close(self) -> None:
        with self._lock:
            entries = list(self._tickets.values())
            self._tickets.clear()
        for entry in entries:
            await _safe_disconnect(entry["client"])
            _unlink(entry.get("tmp_path"))

    # ------------------------------------------------------------------ 内部
    async def _finish(self, entry: dict[str, Any]) -> str:
        client = entry["client"]
        account_type = None
        try:
            try:
                me = await client.get_me()
                if me is not None:
                    account_type = "bot" if me.bot else "personal"
                label = f"@{me.username}" if getattr(me, "username", None) else f"{getattr(me, 'first_name', '') or '账号'} ({me.id})"
                if getattr(me, "username", None):
                    label += f" ({me.id})"
            except Exception:  # noqa: BLE001 - 拿不到资料不影响文件已保存
                label = "账号"
            try:
                client.session.save()
            except Exception:  # noqa: BLE001
                logger.debug("保存临时会话失败", exc_info=True)
            await _safe_disconnect(client)
            tmp_path = entry.get("tmp_path")
            final_path = entry.get("final_path")
            if tmp_path is not None and final_path is not None:
                try:
                    tmp_path.replace(final_path)
                except OSError:
                    logger.exception("会话文件改名失败: %s -> %s", tmp_path, final_path)
                    raise
                if account_type is not None:
                    self._remember_account_type(final_path, final_path.stat(), account_type)
            logger.info("用户会话登录完成：session=%s %s", entry["session_name"], label)
            return label
        finally:
            with self._lock:
                self._tickets.pop(entry["ticket"], None)

    def _require(self, ticket: str) -> dict[str, Any]:
        self._prune()
        with self._lock:
            entry = self._tickets.get(str(ticket or "").strip())
        if entry is None:
            raise ValueError("登录请求已过期，请重新发送验证码")
        return entry

    def _prune(self) -> None:
        now = time.time()
        expired: list[dict[str, Any]] = []
        with self._lock:
            for ticket in [key for key, item in self._tickets.items() if now - item["created_at"] > self.ticket_ttl]:
                expired.append(self._tickets.pop(ticket))
        for entry in expired:
            logger.info("用户会话登录超时，丢弃 ticket=%s", entry["ticket"])
            _close_later(entry["client"], entry.get("tmp_path"), self._loop)


async def _safe_disconnect(client: Any) -> None:
    try:
        await client.disconnect()
    except Exception:  # noqa: BLE001
        logger.debug("断开临时登录客户端失败", exc_info=True)


async def _close_and_cleanup(client: Any, tmp_path: Path | None) -> None:
    await _safe_disconnect(client)
    _unlink(tmp_path)


def _unlink(path: Path | None) -> None:
    """删掉不受大小限制的会话文件（登录中的临时文件、失败的残留）。"""
    if path is None:
        return
    for suffix in ("", "-journal", "-wal", "-shm"):
        target = path if not suffix else path.with_name(path.name + suffix)
        try:
            if target.exists():
                target.unlink()
        except OSError:
            logger.debug("删除会话文件失败: %s", target, exc_info=True)


def _close_later(client: Any, tmp_path: Path | None = None, loop: asyncio.AbstractEventLoop | None = None) -> None:
    if loop is not None and not loop.is_closed() and loop.is_running():
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            loop.create_task(_close_and_cleanup(client, tmp_path))
        else:
            asyncio.run_coroutine_threadsafe(_close_and_cleanup(client, tmp_path), loop)
        return
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        _unlink(tmp_path)
        return
    running.create_task(_close_and_cleanup(client, tmp_path))
