import json
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from telethon.tl import types

from telegram_bot.config import AppConfig, TelegramConfig
from telegram_bot.modules import create_default_registry
from telegram_bot.modules.magnet_export import BEIJING, MagnetExportModule
from telegram_bot.shared import netproxy
from telegram_bot.shared.magnetboard_api import MagnetBoardError, export_csv_sync
from telegram_bot.telegram.client import TelegramAdapter


@pytest.mark.asyncio
@pytest.mark.parametrize("template, filename", [
    ("", "momo_boards_20261202_2100.csv"),
    ("每日板块_{date}_{time}", "每日板块_20261202_2100.csv"),
    ("我的板块.csv", "我的板块.csv"),
])
async def test_daily_export_retries_and_resumes_without_resending(tmp_path, monkeypatch, template, filename):
    config = AppConfig.from_dict({
        "modules": {"magnet_export": True},
        "magnet_export": {"target": "-1001234567890", "forum_ids": ["1080::42", "1080::42"]},
        "magnet_import": {"api_password": "test-password"},
    })
    export_windows = []
    attempts = []
    completed = []

    def export(*args, source_site, forum_ids, created_from, created_before):
        assert forum_ids == ["1080::42"]
        export_windows.append((created_from, created_before))
        if len(export_windows) <= 2:
            args[3].write_bytes(b"forum_id,title\n42,example\n")
            return True
        return False

    async def send(target, path, caption):
        attempts.append(path)
        assert target == "-1001234567890"
        assert path.read_bytes() == b"forum_id,title\n42,example\n"
        assert "21:00" in caption
        if len(attempts) == 1:
            raise RuntimeError("Telegram unavailable")
        completed.append(path.name)

    monkeypatch.setattr("telegram_bot.modules.magnet_export.export_csv_sync", export)

    def make_module():
        module = create_default_registry(config, tmp_path).get("magnet_export")
        assert isinstance(module, MagnetExportModule)
        module.set_sender(send)
        return module

    cutoff = datetime(2026, 12, 2, 21, tzinfo=BEIJING)
    module = make_module()
    await module._tick(cutoff - timedelta(minutes=1))
    assert export_windows == []
    module.update_config({"filename_template": template})
    config.magnet_export = module.config
    with pytest.raises(RuntimeError, match="Telegram unavailable"):
        await module._tick(cutoff)
    await module._tick(cutoff + timedelta(minutes=5))
    restarted = make_module()
    await restarted._tick(cutoff + timedelta(hours=1))
    assert completed == [filename]
    assert {path.name for path in attempts} == {filename}
    assert all(not path.exists() for path in attempts)

    # A missed day's window rolls into the next completed batch. Empty results advance the boundary.
    next_cutoff = cutoff + timedelta(days=2)
    await restarted._tick(next_cutoff)
    await make_module()._tick(next_cutoff + timedelta(minutes=1))
    assert export_windows == [(cutoff - timedelta(days=1), cutoff)] * 2 + [(cutoff, next_cutoff)]
    assert completed == [filename]


@pytest.mark.parametrize("template", ["../board.csv", r"folder\board.csv", "board_{unknown}.csv", ".csv"])
def test_reject_invalid_export_filename(template):
    with pytest.raises(ValueError, match="文件名须为单个文件名"):
        AppConfig.from_dict({"magnet_export": {"filename_template": template}})


@pytest.mark.parametrize("content, content_type, expected", [
    (b"forum_id,title\n42,example\n", "text/csv; charset=utf-8", True),
    (b"forum_id,title\n", "text/csv", False),
    (b"<html>login</html>", "text/html", None),
])
def test_momo_export_uses_web_session_and_filters(tmp_path, monkeypatch, content, content_type, expected):
    cutoff = datetime(2026, 12, 2, 21, tzinfo=BEIJING)
    output = tmp_path / "export.csv"

    def handle(request):
        if request.url.path == "/api/auth/login":
            assert json.loads(request.content)["username"] == "admin"
            return httpx.Response(
                200, headers={"set-cookie": "session_token=example; Path=/"}, json={"success": True},
            )
        assert request.url.path == "/api/data/export"
        assert request.headers["cookie"] == "session_token=example"
        assert json.loads(request.content) == {
            "source_site": "sehuatang",
            "forum_ids": ["42"],
            "created_from": "2026-12-01T21:00:00+08:00",
            "created_before": "2026-12-02T21:00:00+08:00",
            "date_from": "2026-12-01T13:00:00+00:00",
            "date_to": "2026-12-02T12:59:59.999999+00:00",
        }
        return httpx.Response(200, headers={"Content-Type": content_type}, content=content)

    monkeypatch.setattr(
        netproxy, "client_for", lambda _base, **kwargs: httpx.Client(transport=httpx.MockTransport(handle), **kwargs),
    )
    arguments = {
        "source_site": "sehuatang",
        "forum_ids": ["42"],
        "created_from": cutoff - timedelta(days=1),
        "created_before": cutoff,
    }
    if expected is None:
        with pytest.raises(MagnetBoardError, match="未返回 CSV"):
            export_csv_sync("http://momo", "admin", "test-password", output, **arguments)
        assert not output.exists()
    else:
        assert export_csv_sync("http://momo", "admin", "test-password", output, **arguments) is expected
        assert output.read_bytes() == content


@pytest.mark.asyncio
async def test_group_sender_uses_telegram_document_and_rejects_private_peer(tmp_path):
    adapter = TelegramAdapter(TelegramConfig(), tmp_path, AsyncMock())
    adapter.connected = True
    adapter.client = AsyncMock()
    group = types.Chat(
        id=42, title="Example", photo=types.ChatPhotoEmpty(), participants_count=3,
        date=datetime.now(BEIJING), version=0,
    )
    adapter.client.get_entity.return_value = group
    path = Path(tmp_path, "export.csv")
    await adapter.send_group_file("-42", path, "MOMO CSV")
    adapter.client.get_entity.assert_awaited_once_with(-42)
    adapter.client.send_file.assert_awaited_once_with(
        group, str(path), caption="MOMO CSV", force_document=True, parse_mode=None,
    )
    adapter.client.get_entity.return_value = types.User(id=42)
    with pytest.raises(ValueError, match="目标必须是 Telegram 群组"):
        await adapter.send_group_file("@example", path, "MOMO CSV")
    assert adapter.client.send_file.await_count == 1
