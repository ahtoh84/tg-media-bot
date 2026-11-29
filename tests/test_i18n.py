"""Tests for bilingual (English / Simplified Chinese) localization and /lang."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot.handlers import BotHandlers
from src.bot.quality import get_quality_choices
from src.commands.handlers import CommandHandlers
from src.downloaders.ytdlp import friendly_error
from src.i18n import (
    get_bot_commands,
    get_supported_platforms,
    normalize_language,
    t,
)
from src.queue.manager import QueueManager
from src.services.language_store import LanguageStore, get_language_store


class TestI18nHelpers:
    @pytest.mark.parametrize("raw,expected", [
        ("zh", "zh"),
        ("ZH-CN", "zh"),
        ("cn", "zh"),
        ("中文", "zh"),
        ("en", "en"),
        ("English", "en"),
        ("英文", "en"),
        ("fr", None),
        ("", None),
    ])
    def test_normalize_language(self, raw, expected):
        assert normalize_language(raw) == expected

    def test_bot_commands_include_lang_and_chinese_descriptions(self):
        en_cmds = get_bot_commands("en")
        zh_cmds = get_bot_commands("zh")
        assert [c.command for c in en_cmds] == [c.command for c in zh_cmds]
        assert "lang" in [c.command for c in zh_cmds]
        zh_map = {c.command: c.description for c in zh_cmds}
        assert "切换语言" in zh_map["lang"]
        assert "查看帮助" in zh_map["help"]

    def test_quality_choices_localized_to_chinese(self):
        choices = dict((v, label) for label, v in get_quality_choices("zh"))
        assert "最佳画质" in choices["best"]
        assert "仅音频" in choices["audio"]

    def test_supported_platforms_localized(self):
        platforms = get_supported_platforms("zh")
        assert any("Instagram" in p and "轮播" in p for p in platforms)

    def test_friendly_error_chinese(self):
        assert "需要登录" in friendly_error("ERROR: Login required", lang="zh")
        assert "地区限制" in friendly_error("ERROR: blocked it in your country", lang="zh")
        assert friendly_error("", lang="zh") == "下载失败。"


class TestLanguageStore:
    def test_persists_and_reloads(self, tmp_path):
        store_file = tmp_path / "languages.json"
        store = LanguageStore(str(store_file))
        assert store.get(100) == "en"

        assert store.set(100, "zh") == "zh"
        assert store.get(100) == "zh"

        reloaded = LanguageStore(str(store_file))
        assert reloaded.get(100) == "zh"
        assert reloaded.all_chats() == {100: "zh"}

    def test_respects_default_language(self):
        store = LanguageStore("", default_language="zh")
        assert store.get(999) == "zh"

    def test_rejects_unsupported_language(self):
        store = LanguageStore("")
        with pytest.raises(ValueError):
            store.set(100, "jp")


class TestQueueLocalization:
    async def test_chinese_status_and_rate_limit(self):
        q = QueueManager(max_parallel=2, rate_limit_per_user=1)
        assert q.get_status_summary(user_id=1, lang="zh") == "暂无下载记录。"

        task, err = await q.add_task(1, "https://example.com/1", lang="zh")
        assert task is not None and err == ""

        summary = q.get_status_summary(user_id=1, lang="zh")
        assert "任务总数：1" in summary
        assert "排队中: 1" in summary

        task2, err2 = await q.add_task(1, "https://example.com/2", lang="zh")
        assert task2 is None
        assert "并发上限" in err2


def _make_message(text: str, chat_id: int = 42, user_id: int = 7, chat_type: str = "private"):
    msg = SimpleNamespace(
        text=text,
        chat=SimpleNamespace(id=chat_id, type=chat_type),
        from_user=SimpleNamespace(id=user_id),
        is_topic_message=False,
        message_thread_id=None,
        answer=AsyncMock(),
    )
    return msg


class TestLangCommandAndReplies:
    async def test_lang_command_switches_to_chinese_and_updates_menu(self):
        bot = MagicMock()
        bot.set_my_commands = AsyncMock()
        ch = CommandHandlers(bot)

        msg = _make_message("/lang zh", chat_id=123)
        await ch.cmd_lang(msg)

        assert get_language_store().get(123) == "zh"
        bot.set_my_commands.assert_awaited_once()
        cmds = bot.set_my_commands.await_args.args[0]
        scope = bot.set_my_commands.await_args.kwargs["scope"]
        assert any("切换语言" in c.description for c in cmds)
        assert scope.chat_id == 123
        assert "已切换为<b>中文</b>" in msg.answer.await_args.args[0]

        # Subsequent commands in the same chat respond in Chinese
        help_msg = _make_message("/help", chat_id=123)
        await ch.cmd_help(help_msg)
        assert "可用命令" in help_msg.answer.await_args.args[0]
        assert "/lang" in help_msg.answer.await_args.args[0]

        audio_msg = _make_message("/audio", chat_id=123)
        await ch.cmd_audio(audio_msg)
        assert "仅音频模式" in audio_msg.answer.await_args.args[0]

    async def test_lang_command_without_args_shows_buttons(self):
        bot = MagicMock()
        ch = CommandHandlers(bot)
        msg = _make_message("/lang", chat_id=55)

        await ch.cmd_lang(msg)

        markup = msg.answer.await_args.kwargs["reply_markup"]
        callback_data = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        assert callback_data == ["lang:en", "lang:zh"]

    async def test_inline_lang_callback_switches_language_and_menu(self):
        bot = MagicMock()
        bot.set_my_commands = AsyncMock()
        handlers = BotHandlers(bot)
        msg = SimpleNamespace(
            chat=SimpleNamespace(id=77),
            edit_text=AsyncMock(),
        )
        cb = SimpleNamespace(
            data="lang:zh",
            message=msg,
            answer=AsyncMock(),
        )

        await handlers.on_language_choice(cb)

        assert get_language_store().get(77) == "zh"
        bot.set_my_commands.assert_awaited_once()
        cb.answer.assert_awaited_once()
        assert "已切换为<b>中文</b>" in msg.edit_text.await_args.args[0]

    async def test_enqueue_download_invalid_url_in_chinese(self):
        bot = MagicMock()
        bot.send_message = AsyncMock()
        handlers = BotHandlers(bot)
        handlers.language_store.set(88, "zh")

        await handlers.enqueue_download(
            chat_id=88,
            user_id=7,
            url="not-a-url",
            preferred_format=SimpleNamespace(value="auto"),
        )

        sent_text = bot.send_message.await_args.args[1]
        assert "链接无效" in sent_text
