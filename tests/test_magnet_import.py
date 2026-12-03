from __future__ import annotations

import asyncio
import csv
import io
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from telegram_bot.config import AppConfig, MagnetImportConfig, TelegramConfig, magnet_import_config_from_dict
from telegram_bot.modules.base import ModuleCard
from telegram_bot.modules.magnet_import import MagnetImportModule
from telegram_bot.shared import magnetboard_api
from telegram_bot.shared.telegram_download import download_document_resumable

CHAT_ID = -1000000000002
CONTENT = b"id,title\n" + b"x" * 3000


class FakeClient:
    def __init__(self, content: bytes = CONTENT, fail_after: int | None = None) -> None:
        self.content = content
        self.fail_after = fail_after
        self.offsets: list[int] = []
        self.sent: list[dict[str, object]] = []
        self.refetched = 0

    async def iter_download(self, media: object, *, offset: int = 0, request_size: int = 1024, file_size: int | None = None):
        self.offsets.append(offset)
        position = offset
        while position < len(self.content):
            if self.fail_after is not None and position >= self.fail_after:
                self.fail_after = None
                raise ConnectionError("network dropped")
            yield self.content[position : position + request_size]
            position += request_size

    async def send_message(self, chat_id: int, text: str, **kwargs: object) -> None:
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})

    async def get_messages(self, chat_id: int, ids: int) -> object:
        self.refetched += 1
        return None


class FakeImporter:
    def __init__(self, error: Exception | None = None) -> None:
        self.calls: list[dict[str, object]] = []
        self.error = error

    def __call__(self, base_url, username, password, file_path, file_name, **kwargs):
        self.calls.append(
            {"base_url": base_url, "username": username, "password": password, "name": file_name,
             "content": Path(file_path).read_bytes(), **kwargs}
        )
        if self.error:
            raise self.error
        return {
            "success": True,
            "data": {"imported_records": 10, "updated_records": 1, "skipped_records": 2},
        }


def make_message(*, name="x1080x_all_2026-10-09.csv", username="example_sender", chat_id=CHAT_ID, message_id=7, size=None):
    return SimpleNamespace(
        id=message_id,
        chat_id=chat_id,
        sender_id=123,
        sender=SimpleNamespace(username=username),
        document=SimpleNamespace(size=size if size is not None else len(CONTENT)),
        file=SimpleNamespace(name=name, size=size if size is not None else len(CONTENT)),
    )


def make_module(tmp_path: Path, importer=None, **overrides) -> MagnetImportModule:
    overrides.setdefault("watch_chats", [str(CHAT_ID)])
    overrides.setdefault("sender_usernames", ["example_sender"])
    # 手动指令只认 manual_owner_ids；测试里的指令发送者是 123
    overrides.setdefault("manual_owner_ids", [123])
    config = MagnetImportConfig(api_password="secret", **overrides)
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    module = MagnetImportModule(
        ModuleCard("magnet_import", "magnet", "", "automation", enabled=True),
        config,
        tmp_path,
        importer=importer or FakeImporter(),
        sleep=fake_sleep,
    )
    module.sleeps = sleeps
    return module


async def _dispatch(module: MagnetImportModule, message, client):
    result = await module.handle_message(SimpleNamespace(message=message, chat_id=message.chat_id, client=client))
    await module.wait_idle()
    return result


def test_config_defaults_and_parsing() -> None:
    config = AppConfig.from_dict(AppConfig.defaults_dict())
    assert config.magnet_import.watch_chats == []
    assert config.magnet_import.sender_usernames == []
    assert config.modules.magnet_import is False
    assert config.magnet_import.manual_only is False
    assert magnet_import_config_from_dict({"manual_only": True}).manual_only is True
    assert config.magnet_import.file_name_pattern == r"^x1080x.*\.csv$"

    parsed = magnet_import_config_from_dict({"sender_usernames": ["@Foo"], "download_retries": 99, "api_base_url": "http://a/"})
    assert parsed.sender_usernames == ["Foo"]
    assert parsed.download_retries == 20
    assert parsed.api_base_url == "http://a"


def test_password_is_masked_and_preserved(tmp_path: Path) -> None:
    module = make_module(tmp_path)
    assert module.card.config["api_password"] == ""
    assert module.card.config["has_api_password"] is True

    module.update_config({"api_password": "", "reply_text": "ok"})
    assert module.config.api_password == "secret"
    assert module.config.reply_text == "ok"
    module.update_config({"api_password": "new"})
    assert module.config.api_password == "new"

    app = AppConfig()
    app.magnet_import.api_password = "secret"
    assert app.public_dict()["magnet_import"]["api_password"] != "secret"


def test_imports_csv_replies_and_cleans_up(tmp_path: Path) -> None:
    importer = FakeImporter()
    module = make_module(tmp_path, importer)
    client = FakeClient()

    result = asyncio.run(_dispatch(module, make_message(), client))

    assert result.status == "handled"
    assert len(importer.calls) == 1
    call = importer.calls[0]
    assert call["content"] == CONTENT
    assert call["password"] == "secret"
    assert call["update_existing"] is False and call["skip_duplicates"] is True
    assert len(client.sent) == 1
    reply = client.sent[0]
    assert reply["chat_id"] == CHAT_ID and reply["reply_to"] == 7
    assert reply["text"].startswith("✅ 已自动导入")
    assert "校对：共" in reply["text"] and "导入：新增" in reply["text"]
    assert list((tmp_path / "runtime/tmp/magnet_import").iterdir()) == []
    state = json.loads((tmp_path / "runtime/data/magnet_import_state.json").read_text(encoding="utf-8"))
    assert state["processed"][f"{CHAT_ID}:7"]["status"] == "imported"
    assert module.card.metrics["imported"] == 1

    # 同一消息（编辑或重复事件）不会再次导入
    asyncio.run(_dispatch(module, make_message(), client))
    assert len(importer.calls) == 1


def test_state_survives_restart(tmp_path: Path) -> None:
    asyncio.run(_dispatch(make_module(tmp_path), make_message(), FakeClient()))
    importer = FakeImporter()
    module = make_module(tmp_path, importer)
    result = asyncio.run(_dispatch(module, make_message(), FakeClient()))
    assert result.status == "ignored"
    assert importer.calls == []


def test_history_migration_clear_and_dedup_reset_are_independent(tmp_path):
    state_path = tmp_path / "runtime/data/magnet_import_state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    legacy = {"file": make_message().file.name, "at": "2026-12-02 14:58:00", "status": "imported"}
    state_path.write_text(json.dumps({"processed": {f"{CHAT_ID}:7": legacy}}), encoding="utf-8")

    importer = FakeImporter()
    module = make_module(tmp_path, importer)
    assert module.import_history() == [legacy]
    module.update_import_history("clear")
    module = make_module(tmp_path, importer)
    assert module.import_history() == []
    asyncio.run(_dispatch(module, make_message(), FakeClient()))
    assert importer.calls == []

    module.update_import_history("reset-dedup")
    asyncio.run(_dispatch(module, make_message(), FakeClient()))
    assert len(importer.calls) == 1
    row, = module.import_history()
    assert row["sender_username"] == "example_sender"
    assert row["source"] == "automatic"
    assert row["counts"]["imported"] == 10
    assert module.card.metrics["last_result"] == {field: row[field] for field in ("at", "file", "status")}
    module._set_last("next.csv", "importing", "读取中")
    assert module.card.metrics["last_result"]["file"] == row["file"]
    module.update_import_history("reset-dedup")
    assert make_module(tmp_path).import_history() == [row]


def test_legacy_private_recipient_is_migrated_and_switch_controls_delivery(tmp_path: Path) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"magnet_import": {"auto_reply_private_chat_id": " 123456789 "}}))
    config = AppConfig.load(config_path)
    assert config.magnet_import.private_replies is True
    assert config.magnet_import.private_reply_recipient == "custom"
    assert config.magnet_import.private_reply_recipient_id == 123456789

    module = make_module(tmp_path)
    client = FakeClient()
    module.update_config({"auto_reply_private_chat_id": " 123456789 "})
    assert module.card.config["private_reply_chat_id"] == "123456789"
    assert module.card.config["private_replies"] is True

    result = asyncio.run(_dispatch(module, make_message(), client))

    assert result.status == "handled"
    assert len(client.sent) == 1
    assert client.sent[0]["chat_id"] == 123456789
    assert client.sent[0]["reply_to"] is None
    assert client.sent[0]["text"].startswith("✅ 已自动导入")

    module.update_config({"private_replies": False})
    asyncio.run(_dispatch(module, make_message(message_id=8), client))
    assert client.sent[-1]["chat_id"] == CHAT_ID
    assert client.sent[-1]["reply_to"] == 8
    assert module.config.private_reply_recipient_id == 123456789
    config.magnet_import = module.config
    config.save(config_path)
    saved = AppConfig.load(config_path).magnet_import
    assert saved.private_replies is False
    assert saved.private_reply_recipient_id == 123456789


def test_private_replies_use_the_single_manual_owner_if_no_recipient_is_set():
    config = magnet_import_config_from_dict({"private_replies": True, "manual_owner_ids": [123]})
    assert config.private_reply_recipient == "manual_owner"
    assert config.private_reply_recipient_id == 123
    with pytest.raises(ValueError, match="手动指令用户 ID"):
        magnet_import_config_from_dict({"private_replies": True, "manual_owner_ids": [123, 456]})


def test_switching_private_recipient_keeps_the_saved_custom_id(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({
        "magnet_import": {"private_replies": True, "private_reply_chat_id": "456", "manual_owner_ids": [123]},
    }))
    saved = AppConfig.load(config_path).magnet_import
    assert saved.private_reply_recipient == "custom"
    assert saved.private_reply_recipient_id == 456

    module = make_module(tmp_path, private_replies=True)
    module.update_config({"private_reply_recipient": "custom", "private_reply_chat_id": "456"})
    client = FakeClient()
    asyncio.run(_dispatch(module, make_message(), client))
    module.update_config({"private_reply_recipient": "manual_owner"})
    asyncio.run(_dispatch(module, make_message(message_id=8), client))

    assert [reply["chat_id"] for reply in client.sent] == [456, 123]
    assert module.config.private_reply_chat_id == "456"
    with pytest.raises(ValueError, match="自定义接收人"):
        module.update_config({"private_reply_recipient": "custom", "private_reply_chat_id": ""})


def test_ignores_unmatched_messages(tmp_path: Path) -> None:
    importer = FakeImporter()
    module = make_module(tmp_path, importer)
    client = FakeClient()
    for message in (
        make_message(username="someone"),
        make_message(chat_id=-100999),
        make_message(name="notes.txt"),
        make_message(name="other_all_2026-10-09.csv"),
        make_message(name="backup_x1080x_2026-10-09.csv"),
        make_message(name="x1080x_all_2026-10-09.txt"),
    ):
        assert asyncio.run(_dispatch(module, message, client)).status == "ignored"
    no_doc = make_message()
    no_doc.document = None
    assert asyncio.run(_dispatch(module, no_doc, client)).status == "ignored"
    assert importer.calls == []


def test_import_failure_does_not_reply_and_cleans_up(tmp_path: Path) -> None:
    importer = FakeImporter(RuntimeError("登录失败"))
    module = make_module(tmp_path, importer)
    client = FakeClient()

    asyncio.run(_dispatch(module, make_message(), client))

    assert client.sent == []
    assert list((tmp_path / "runtime/tmp/magnet_import").iterdir()) == []
    assert module.card.metrics["last"]["status"] == "failed"
    assert "登录失败" in module.card.metrics["last"]["detail"]


def test_missing_credentials_skip_download(tmp_path: Path) -> None:
    importer = FakeImporter()
    module = make_module(tmp_path, importer)
    module.config.api_password = ""
    client = FakeClient()
    asyncio.run(_dispatch(module, make_message(), client))
    assert client.offsets == [] and importer.calls == []


def test_download_resumes_after_failure(tmp_path: Path) -> None:
    client = FakeClient(fail_after=2048)
    message = make_message()
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    async def refetch():
        return await client.get_messages(CHAT_ID, ids=7)

    dest = tmp_path / "out.csv"
    size = asyncio.run(
        download_document_resumable(client, message, dest, retries=3, refetch=refetch, sleep=fake_sleep, request_size=1024)
    )
    assert size == len(CONTENT)
    assert dest.read_bytes() == CONTENT
    assert client.offsets == [0, 2048]
    assert client.refetched == 1 and len(sleeps) == 1
    assert not (tmp_path / "out.csv.part").exists()


def test_download_rejects_size_mismatch(tmp_path: Path) -> None:
    async def noop(_):
        return None

    client = FakeClient()
    message = make_message(size=len(CONTENT) + 10)
    try:
        asyncio.run(download_document_resumable(client, message, tmp_path / "x.csv", retries=2, sleep=noop, request_size=1024))
    except IOError as exc:
        assert "下载不完整" in str(exc)
    else:
        raise AssertionError("size mismatch should fail")


class ManualClient(FakeClient):
    def __init__(self, *, admin=False, creator=False):
        super().__init__()
        self.admin = admin
        self.creator = creator

    async def get_me(self):
        return SimpleNamespace(username="test_import_bot")

    async def get_permissions(self, chat_id, sender_id):
        return SimpleNamespace(is_admin=self.admin, is_creator=self.creator)


def make_command(reply=None, *, text="@test_import_bot 导入", sender_id=123):
    async def get_reply_message():
        return reply
    return SimpleNamespace(id=90, chat_id=CHAT_ID, sender_id=sender_id,
                           sender=SimpleNamespace(username="example_sender"),
                           raw_text=text, get_reply_message=get_reply_message)


def test_manual_mode_does_not_import_upload(tmp_path):
    importer = FakeImporter()
    module = make_module(tmp_path, importer, manual_only=True)
    asyncio.run(_dispatch(module, make_message(), ManualClient()))
    assert importer.calls == []


def test_short_import_command_preserves_owner_authorization(tmp_path):
    for index, command in enumerate(("/import", "/导入")):
        _check_short_import_authorization(tmp_path / str(index), command)


def _check_short_import_authorization(tmp_path, command):
    importer = FakeImporter()
    module = make_module(tmp_path, importer, manual_only=True,
                         sender_ids=["123"], sender_usernames=[])
    client = ManualClient(admin=True)
    denied = make_command(make_message(), text=command, sender_id=999)
    asyncio.run(_dispatch(module, denied, client))
    assert importer.calls == []
    cmd = make_command(make_message(), text=command)
    asyncio.run(_dispatch(module, cmd, client))
    assert len(importer.calls) == 1
    assert client.sent[-1]["reply_to"] == cmd.id


def test_manual_reply_imports_other_senders_csv_and_deduplicates(tmp_path):
    importer = FakeImporter()
    module = make_module(tmp_path, importer, manual_only=True)
    client = ManualClient()
    cmd = make_command(make_message(username="other_uploader"))
    asyncio.run(_dispatch(module, cmd, client))
    asyncio.run(_dispatch(module, cmd, client))
    assert len(importer.calls) == 1
    assert client.sent[0]["reply_to"] == 90
    assert "处理" in client.sent[1]["text"]


def test_manual_ignores_other_bot_and_plain_mentions(tmp_path):
    importer = FakeImporter()
    module = make_module(tmp_path, importer, manual_only=True)
    for text in ["@other_bot 导入", "导入", "@test_import_bot", "@test_import_bot 导入 extra"]:
        asyncio.run(_dispatch(module, make_command(make_message(), text=text), ManualClient()))
    assert importer.calls == []


def test_manual_missing_csv_explains_usage(tmp_path):
    module = make_module(tmp_path, manual_only=True)
    client = ManualClient()
    asyncio.run(_dispatch(module, make_command(), client))
    asyncio.run(_dispatch(module, make_command(make_message(name="no.txt")), client))
    assert len(client.sent) == 2
    assert all("CSV" in x["text"] for x in client.sent)


def test_manual_without_owner_list_only_allows_group_creator(tmp_path):
    """名单为空时只认群主：管理员也不行（授权名单对手动指令无效）。"""
    for creator in [False, True]:
        importer = FakeImporter()
        module = make_module(
            tmp_path / str(creator),
            importer,
            manual_only=True,
            sender_usernames=[],
            sender_ids=[],
            manual_owner_ids=[],
            silent_denied=False,
        )
        client = ManualClient(admin=True, creator=creator)
        asyncio.run(_dispatch(module, make_command(make_message()), client))
        assert len(importer.calls) == int(creator)
        if not creator:
            assert "指定的管理员" in client.sent[0]["text"]


def test_authorized_sender_cannot_trigger_manual_import(tmp_path):
    """授权用户名 / 授权用户 ID 只对自动导入生效，不能手动触发。"""
    importer = FakeImporter()
    module = make_module(
        tmp_path,
        importer,
        manual_only=True,
        sender_ids=["123"],
        sender_usernames=["example_sender"],
        manual_owner_ids=[],
    )
    client = ManualClient(admin=True, creator=False)
    for text in ("/导入", "@test_import_bot 导入"):
        result = asyncio.run(_dispatch(module, make_command(make_message(), text=text), client))
        assert result.status == "ignored", text
    assert importer.calls == []
    assert client.sent == []
    assert module.card.metrics["denied"] == 2


def test_manual_owner_list_overrides_authorized_sender(tmp_path):
    importer = FakeImporter()
    module = make_module(
        tmp_path,
        importer,
        manual_only=True,
        sender_ids=["123"],
        sender_usernames=[],
        manual_owner_ids=[999],
    )
    client = ManualClient(admin=True)
    denied = asyncio.run(_dispatch(module, make_command(make_message(), sender_id=123), client))
    assert denied.status == "ignored"
    allowed = asyncio.run(_dispatch(module, make_command(make_message(), sender_id=999), client))
    assert allowed.status == "handled"
    assert len(importer.calls) == 1


def test_unauthorized_command_is_silent_by_default(tmp_path):
    """别人发指令或 @机器人：默认一个字都不回，只在后台记拦截次数。"""
    importer = FakeImporter()
    module = make_module(
        tmp_path,
        importer,
        manual_only=True,
        manual_commands=["/import", "/导入", "导入"],
        sender_ids=["123"],
        sender_usernames=[],
    )
    client = ManualClient(admin=True)  # 连群管理员也不放行，因为授权名单非空
    for text in ("导入", "/导入", "/import", "@test_import_bot 导入"):
        result = asyncio.run(_dispatch(module, make_command(make_message(), text=text, sender_id=999), client))
        assert result.status == "ignored", text
    assert client.sent == []
    assert importer.calls == []
    assert module.card.metrics["denied"] == 4
    state = json.loads((tmp_path / "runtime/data/magnet_import_state.json").read_text(encoding="utf-8"))
    assert state["denied"] == 4


def test_manual_rejects_cross_chat_reply(tmp_path):
    importer = FakeImporter()
    module = make_module(tmp_path, importer, manual_only=True)
    asyncio.run(_dispatch(module, make_command(make_message(chat_id=-1009)), ManualClient()))
    assert importer.calls == []


def test_manual_failed_import_replies_and_allows_retry(tmp_path):
    importer = FakeImporter(RuntimeError("bad credentials"))
    module = make_module(tmp_path, importer, manual_only=True)
    client = ManualClient()
    cmd = make_command(make_message())
    asyncio.run(_dispatch(module, cmd, client))
    assert "导入失败" in client.sent[0]["text"]
    assert "bad credentials" not in client.sent[0]["text"]
    importer.error = None
    asyncio.run(_dispatch(module, cmd, client))
    assert len(importer.calls) == 2
    assert [(row["source"], row["status"]) for row in module.import_history()] == [
        ("manual", "imported"), ("manual", "failed")
    ]


@pytest.mark.parametrize("manual", [False, True])
def test_failed_import_sends_notice_only_to_private_chat(tmp_path, manual):
    importer = FakeImporter(RuntimeError("momo offline"))
    module = make_module(tmp_path, importer, manual_only=manual, private_replies=True)
    client = ManualClient()
    message = make_message()
    asyncio.run(_dispatch(module, make_command(message) if manual else message, client))

    assert client.sent == [{"chat_id": 123, "reply_to": None, "text": module.config.reply_failed_text}]


def test_private_reply_delivery_failure_does_not_fall_back_to_group(tmp_path):
    module = make_module(tmp_path, private_replies=True)

    class UnreachablePrivateChat(FakeClient):
        async def send_message(self, chat_id, text, **kwargs):
            await super().send_message(chat_id, text, **kwargs)
            raise ValueError("private chat unavailable")

    client = UnreachablePrivateChat()
    asyncio.run(_dispatch(module, make_message(), client))
    assert [(reply["chat_id"], reply["reply_to"]) for reply in client.sent] == [(123, None)]


def test_render_reply_only_replaces_known_placeholders():
    from telegram_bot.modules.magnet_import import render_reply

    assert render_reply("新增 {imported} 条，{unknown} 原样", imported=3) == "新增 3 条，{unknown} 原样"
    assert render_reply("花括号 { 与 } 不报错") == "花括号 { 与 } 不报错"
    assert render_reply("") == ""
    assert render_reply(None) == ""


def test_config_parses_commands_and_reply_texts():
    parsed = magnet_import_config_from_dict({})
    assert parsed.manual_commands == ["/import", "/导入"]
    assert parsed.manual_mention_commands == ["导入", "/import"]
    assert "{imported}" in parsed.manual_success_text
    assert parsed.silent_denied is True
    assert magnet_import_config_from_dict({"silent_denied": False}).silent_denied is False

    custom = magnet_import_config_from_dict(
        {
            "manual_commands": ["入库", " 入库 ", "", "/in"],
            "manual_mention_commands": [],
            "reply_denied_text": "",
            "reply_failed_text": "失败了：{file}",
        }
    )
    assert custom.manual_commands == ["入库", "/in"]
    # 空列表/空文案回落默认，避免后台误清空后无法触发或不回复
    assert custom.manual_mention_commands == ["导入", "/import"]
    assert custom.reply_denied_text == MagnetImportConfig().reply_denied_text
    assert custom.reply_failed_text == MagnetImportConfig.reply_failed_text


def test_manual_command_variants_are_accepted(tmp_path):
    for index, text in enumerate(
        ["/import", "/IMPORT", "/import@test_import_bot", "@test_import_bot 导入", "@test_import_bot /import"]
    ):
        importer = FakeImporter()
        module = make_module(tmp_path / str(index), importer, manual_only=True)
        result = asyncio.run(_dispatch(module, make_command(make_message(), text=text), ManualClient()))
        assert result.status == "handled", text
        assert len(importer.calls) == 1, text


def test_custom_commands_and_reply_texts_take_effect(tmp_path):
    importer = FakeImporter()
    module = make_module(
        tmp_path,
        importer,
        manual_only=True,
        manual_commands=["入库"],
        manual_mention_commands=["入库"],
        sender_ids=["123"],
        sender_usernames=[],
        silent_denied=False,
        manual_success_text="搞定 {file}：新增 {imported} 更新 {updated} 跳过 {skipped}",
    )
    client = ManualClient()

    # 旧指令不再生效
    assert asyncio.run(_dispatch(module, make_command(make_message(), text="/import"), client)).status == "ignored"

    # 新指令生效，且自定义成功文案被渲染
    cmd = make_command(make_message(), text="入库")
    asyncio.run(_dispatch(module, cmd, client))
    assert len(importer.calls) == 1
    assert client.sent[-1]["text"] == "搞定 x1080x_all_2026-10-09.csv：新增 10 更新 1 跳过 2"

    # 默认提示里的 {command} 会替换成实际指令
    asyncio.run(_dispatch(module, make_command(text="入库"), client))
    assert client.sent[-1]["text"] == "请回复一条 CSV 文件消息，再发送 入库。"

    denied = make_command(make_message(), text="入库", sender_id=999)
    asyncio.run(_dispatch(module, denied, client))
    assert client.sent[-1]["text"] == MagnetImportConfig.reply_denied_text


def test_oversized_reply_uses_size_placeholders(tmp_path):
    module = make_module(
        tmp_path,
        manual_only=True,
        max_file_size_mb=1,
    )
    client = ManualClient()
    asyncio.run(_dispatch(module, make_command(make_message(size=2 * 1024 * 1024)), client))
    assert client.sent[-1]["text"] == "文件超过 1 MB，无法导入。"


PRECHECK_CSV = (
    "code,magnets,magnet_hash,source_site\n"
    'ABP-975,"ed2k://|file|a.mp4|1|0123456789ABCDEF0123456789ABCDEF|/",ltx-2085,ltx\n'
    'IPX-001,"ed2k://|file|b.mp4|2|FEDCBA9876543210FEDCBA9876543210|/",,ltx\n'
).encode()


def test_precheck_drops_rows_already_in_momo(tmp_path):
    importer = FakeImporter()
    module = make_module(tmp_path, importer)
    module._existing_lookup = lambda: (lambda code, ed2k, site="": code == "ABP-975")
    client = FakeClient(content=PRECHECK_CSV)

    result = asyncio.run(_dispatch(module, make_message(size=len(PRECHECK_CSV)), client))

    assert result.status == "handled"
    assert len(importer.calls) == 1
    uploaded = importer.calls[0]["content"].decode()
    assert "IPX-001" in uploaded
    assert "ABP-975" not in uploaded
    # 占位哈希 ltx-2085 之外的这行也换成了 32 位文件哈希
    assert "fedcba9876543210fedcba9876543210" in uploaded


@pytest.mark.parametrize("total_response", [165_000, None, 503])
def test_precheck_skips_unbounded_sites_and_keeps_other_sources(tmp_path, monkeypatch, total_response):
    magnet = "ed2k://|file|a.mp4|1|0123456789ABCDEF0123456789ABCDEF|/"
    content = (
        "code,magnets,magnet_hash,source_site\n"
        f"TEST-123,{magnet},ltx-post,ltx\n"
        f"TEST-123,{magnet},other-post,agaghhh\n"
    ).encode()
    requests = []

    def handle(request):
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"success": True})
        assert request.url.path == "/api/magnets"
        site = request.url.params["source_site"]
        requests.append((site, request.url.params["page"]))
        assert "q" not in request.url.params
        if site == "ltx":
            return httpx.Response(200, json={"data": {"total": 1, "total_pages": 1, "data": [
                {"code": "TEST-123", "source_site": site, "magnets": [magnet]},
            ]}})
        if total_response == 503:
            return httpx.Response(503, json={"detail": "unavailable"})
        return httpx.Response(200, json={"data": {"total": total_response, "data": []}})

    def client_for(*args, **kwargs):
        return httpx.Client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(magnetboard_api.netproxy, "client_for", client_for)
    importer = FakeImporter()
    module = make_module(tmp_path, importer)
    data = FakeClient(content=content)
    asyncio.run(_dispatch(module, make_message(size=len(content)), data))

    assert requests == [("ltx", "1"), ("agaghhh", "1")]
    uploaded = importer.calls[0]["content"].decode()
    rows = list(csv.DictReader(io.StringIO(uploaded)))
    assert [(row["source_site"], row["magnet_hash"]) for row in rows] == [("agaghhh", "other-post")]


def test_all_rows_known_skips_upload_and_reports_existing(tmp_path):
    importer = FakeImporter()
    module = make_module(tmp_path, importer, reply_text="已有 {existing} 条，跳过 {skipped}")
    module._existing_lookup = lambda: (lambda code, ed2k, site="": True)
    client = FakeClient(content=PRECHECK_CSV)

    asyncio.run(_dispatch(module, make_message(size=len(PRECHECK_CSV)), client))

    assert importer.calls == []
    assert client.sent[-1]["text"] == "已有 2 条，跳过 2"


def test_default_reply_reports_file_and_upload_stats(tmp_path):
    """默认模板要把「校对」与「导入」两段数字都写清楚，用 total/valid/existing/normalized 占位符。"""
    importer = FakeImporter()
    module = make_module(tmp_path, importer, manual_only=True)
    module._existing_lookup = lambda: (lambda code, ed2k, site="": code == "ABP-975")
    client = ManualClient()
    client.content = PRECHECK_CSV

    asyncio.run(_dispatch(module, make_command(make_message(size=len(PRECHECK_CSV))), client))

    text = client.sent[-1]["text"]
    assert "校对：共 2 行，有效 1 行" in text
    assert "预检：库里已有 1 条" in text
    assert "{total}" not in text and "{existing}" not in text


def test_precheck_error_does_not_block_import(tmp_path):
    importer = FakeImporter()
    module = make_module(tmp_path, importer)

    def boom(code, ed2k, site=""):
        raise RuntimeError("momo 挂了")

    module._existing_lookup = lambda: boom
    client = FakeClient(content=PRECHECK_CSV)

    asyncio.run(_dispatch(module, make_message(size=len(PRECHECK_CSV)), client))

    assert len(importer.calls) == 1
    assert b"IPX-001" in importer.calls[0]["content"]


def test_manual_command_still_works_in_auto_mode_and_replies_privately(tmp_path):
    """自动模式下，回复 CSV 发 /导入 仍然要能手动触发（手动模式在任何情况下都生效）。"""
    importer = FakeImporter()
    module = make_module(
        tmp_path, importer, manual_only=False, sender_ids=["123"], sender_usernames=[],
        private_replies=True, private_reply_recipient="custom", private_reply_chat_id="123456789",
    )
    client = ManualClient()
    command = make_command(make_message())
    asyncio.run(_dispatch(module, command, client))
    assert len(importer.calls) == 1
    assert client.sent[-1]["chat_id"] == 123456789
    assert client.sent[-1]["reply_to"] is None


def test_auto_mode_ignores_plain_upload_from_unauthorized_sender(tmp_path):
    """自动模式下，非授权用户直接上传的 CSV 不导入。"""
    importer = FakeImporter()
    module = make_module(tmp_path, importer, manual_only=False,
                         sender_ids=["999"], sender_usernames=[])
    asyncio.run(_dispatch(module, make_message(), FakeClient()))
    assert importer.calls == []


def test_auto_mode_imports_plain_upload_from_authorized_sender(tmp_path):
    """自动模式下，授权用户直接上传且文件名命中规则时自动导入。"""
    importer = FakeImporter()
    module = make_module(tmp_path, importer, manual_only=False,
                         sender_ids=["123"], sender_usernames=[])
    asyncio.run(_dispatch(module, make_message(), FakeClient()))
    assert len(importer.calls) == 1


def test_personal_monitor_uses_personal_download_and_bot_reply(tmp_path, monkeypatch):
    from telegram_bot.modules import magnet_import

    listeners = []

    class FakeListener:
        def __init__(self, config, root, callback, *, existing_user_session):
            assert existing_user_session and not config.bot_token
            self.config = config
            self.callback = callback
            self.client = ManualClient()
            self.connected = False
            self.last_error = ""
            listeners.append(self)

        async def start(self):
            self.connected = True

        async def stop(self):
            self.connected = False

    monkeypatch.setattr(magnet_import, "TelegramAdapter", FakeListener)
    importer = FakeImporter()
    module = make_module(tmp_path, importer, monitor_account="personal", monitor_session_name="csv_user")
    bot = FakeClient()
    module.set_telegram_adapter(SimpleNamespace(
        client=bot, connected=True, username="test_import_bot",
        config=TelegramConfig(enabled=True, api_id=1, api_hash="test", bot_token="123:test"),
    ))

    async def run():
        await module.start()
        listener, = listeners
        assert listener.config.monitored_groups == [str(CHAT_ID)]
        assert listener.config.session_name == "csv_user"
        assert (await _dispatch(module, make_message(), bot)).status == "ignored"
        msg = make_message()
        await listener.callback(SimpleNamespace(message=msg, chat_id=CHAT_ID, client=listener.client))
        await module.wait_idle()
        assert len(importer.calls) == 1
        assert listener.client.offsets == [0]
        assert listener.client.sent == []
        assert bot.sent[0]["chat_id"] == CHAT_ID and bot.sent[0]["reply_to"] is None

        command = make_command(make_message(message_id=8), text="/import@test_import_bot")
        await listener.callback(SimpleNamespace(message=command, chat_id=CHAT_ID, client=listener.client))
        await module.wait_idle()
        assert len(importer.calls) == 2 and len(bot.sent) == 2

        module.update_config({"monitor_account": "bot"})
        await module.refresh_personal_monitor()
        assert not listener.connected
        msg = make_message(message_id=9)
        await listener.callback(SimpleNamespace(message=msg, chat_id=CHAT_ID, client=listener.client))
        assert (await _dispatch(module, msg, bot)).status == "handled"
        assert len(importer.calls) == 3 and bot.sent[-1]["reply_to"] == 9
        await module.stop()

    asyncio.run(run())

