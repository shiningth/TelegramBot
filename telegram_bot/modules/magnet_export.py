from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from telegram_bot.config import MagnetExportConfig, MagnetImportConfig, write_json_atomic
from telegram_bot.shared.contracts import HandlerResult
from telegram_bot.shared.magnetboard_api import export_csv_sync

from .base import ModuleCard

logger = logging.getLogger(__name__)
BEIJING = timezone(timedelta(hours=8))
FileSender = Callable[[str, Path, str], Awaitable[None]]


class MagnetExportModule:
    def __init__(
        self,
        card: ModuleCard,
        config: MagnetExportConfig,
        magnet: MagnetImportConfig,
        data_dir: Path,
    ) -> None:
        self.card = card
        self.config = config
        self.magnet = magnet
        self.card.config = asdict(config)
        self.state_path = data_dir / "magnet_export_state.json"
        self._sender: FileSender | None = None
        self._task: asyncio.Task[None] | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._pending_state: dict[str, Any] | None = None

    def set_sender(self, sender: FileSender) -> None:
        self._sender = sender

    def update_config(self, values: dict[str, Any]) -> None:
        self.config = MagnetExportConfig.from_dict({**asdict(self.config), **values})
        self.card.config = asdict(self.config)

    async def start(self) -> None:
        async with self._lifecycle_lock:
            if self.card.enabled and (self._task is None or self._task.done()):
                self.card.status = "running"
                self._task = asyncio.create_task(self._run_loop(), name="magnet-export")

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            if self._task is not None:
                self._task.cancel()
                await asyncio.gather(self._task, return_exceptions=True)
                self._task = None
            self.card.status = "stopped"

    async def handle_message(self, message: Any) -> HandlerResult:
        return HandlerResult.ignored(self.card.id)

    async def _run_loop(self) -> None:
        while self.card.enabled:
            delay = 15
            try:
                await self._tick(datetime.now(BEIJING))
                self.card.status = "running"
            except Exception as exc:
                error = str(exc)[:240] or type(exc).__name__
                self.card.status = "error"
                self.card.metrics["detail"] = error
                logger.warning("MOMO 自动导出失败，5 分钟后重试：%s", error)
                delay = 300
            await asyncio.sleep(delay)

    async def _tick(self, now: datetime) -> None:
        if self._pending_state is not None:
            self._save_checkpoint(self._pending_state)
        config, magnet, sender = self.config, self.magnet, self._sender
        if not config.target or not config.forum_ids:
            self.card.metrics = {"detail": "请填写目标群和至少一个板块 ID"}
            return
        if not magnet.api_base_url or not magnet.api_username or not magnet.api_password:
            self.card.metrics = {"detail": "请在导入配置中填写 MOMO 管理员连接信息"}
            return
        if sender is None:
            raise RuntimeError("Telegram 文件发送服务未配置")

        now = now.astimezone(BEIJING)
        cutoff = datetime.combine(now.date(), time.fromisoformat(config.daily_time), BEIJING)
        if cutoff > now:
            cutoff -= timedelta(days=1)
        scope = self._scope(config, magnet)
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            state = {}

        if state.get("scope") != scope:
            # 新配置从下一个日程开始，第一次发送覆盖此前一个周期。
            self._save_checkpoint({"scope": scope, "cutoff": cutoff.isoformat()})
            self.card.metrics = {"detail": "等待首次定时导出"}
            return
        previous = datetime.fromisoformat(state["cutoff"])
        if previous >= cutoff:
            self.card.metrics = {"detail": state.get("detail", "等待首次定时导出")}
            return

        self.card.metrics = {"detail": "正在从 MOMO 导出 CSV…"}
        with TemporaryDirectory(prefix="momo-export-") as directory:
            path = Path(directory) / config.export_filename(cutoff)
            has_rows = await asyncio.to_thread(
                export_csv_sync,
                magnet.api_base_url, magnet.api_username, magnet.api_password, path,
                source_site=config.source_site, forum_ids=config.forum_ids,
                created_from=previous, created_before=cutoff,
            )
            if not self.card.enabled or self.config != config or self.magnet != magnet:
                return
            checkpoint = {"scope": scope, "cutoff": cutoff.isoformat()}
            if has_rows:
                caption = f"MOMO 板块新增 CSV\n北京时间 {previous:%Y-%m-%d %H:%M} 至 {cutoff:%Y-%m-%d %H:%M}"
                checkpoint["detail"] = f"已发送 {path.name} 至 {config.target}"
                delivery = asyncio.create_task(self._send_and_save(sender, config.target, path, caption, checkpoint))
                try:
                    await asyncio.shield(delivery)
                except asyncio.CancelledError:
                    # 停止服务时等已经开始的发送完成，并在移除文件前保存截止时间。
                    await asyncio.gather(delivery, return_exceptions=True)
                    raise
            else:
                checkpoint["detail"] = f"{cutoff:%Y-%m-%d %H:%M} 前无新增"
                self._save_checkpoint(checkpoint)
        self.card.metrics = {"detail": checkpoint["detail"]}
        logger.info("MOMO 自动导出：%s", checkpoint["detail"])

    async def _send_and_save(
        self, sender: FileSender, target: str, path: Path, caption: str, checkpoint: dict[str, Any],
    ) -> None:
        await sender(target, path, caption)
        self._save_checkpoint(checkpoint)

    def _save_checkpoint(self, state: dict[str, Any]) -> None:
        self._pending_state = state
        try:
            write_json_atomic(self.state_path, state)
        except OSError as exc:
            raise RuntimeError(f"保存 MOMO 导出进度失败：{exc}") from exc
        self._pending_state = None

    @staticmethod
    def _scope(config: MagnetExportConfig, magnet: MagnetImportConfig) -> str:
        values = [magnet.api_base_url.rstrip("/"), config.target.lower(), config.source_site, sorted(config.forum_ids)]
        return hashlib.sha256(json.dumps(values).encode()).hexdigest()
