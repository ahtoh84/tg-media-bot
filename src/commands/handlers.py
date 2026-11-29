"""Command handlers for bot commands."""

from aiogram import Bot, types
from aiogram.types import BotCommandScopeChat, InlineKeyboardButton, InlineKeyboardMarkup

from ..i18n import (
    get_bot_commands,
    get_supported_platforms,
    normalize_language,
    t,
)
from ..queue import get_queue_manager
from ..services.language_store import get_language_store
from ..services.uploader import UploaderService
from ..types.download import MediaFormat
from ..utils.logger import get_logger

logger = get_logger()


# Supported platforms list (kept for backwards compatibility)
SUPPORTED_PLATFORMS = get_supported_platforms("en")


async def sync_chat_commands(bot: Bot, chat_id: int, lang: str) -> None:
    """Update Telegram's `/` command menu descriptions for a specific chat."""
    try:
        await bot.set_my_commands(
            get_bot_commands(lang),
            scope=BotCommandScopeChat(chat_id=chat_id),
        )
    except Exception as e:
        logger.warning(f"Could not update chat command menu for {chat_id}: {e}")


class CommandHandlers:
    """Handlers for bot commands."""

    HELP_TEXT = t("help_body", "en")

    def __init__(self, bot: Bot):
        self.bot = bot
        self.queue = get_queue_manager()
        self.uploader = UploaderService(bot)

    def _lang(self, message: types.Message) -> str:
        chat = getattr(message, "chat", None)
        chat_id = getattr(chat, "id", None)
        return get_language_store().get(chat_id)

    async def cmd_start(self, message: types.Message):
        """Handle /start command."""
        lang = self._lang(message)
        await message.answer(t("start_welcome", lang), parse_mode="HTML")

    async def cmd_help(self, message: types.Message):
        """Handle /help command."""
        lang = self._lang(message)
        platforms_text = "\n".join(f"• {p}" for p in get_supported_platforms(lang))
        await message.answer(
            t("help_body", lang) + platforms_text,
            parse_mode="HTML",
        )

    async def cmd_audio(self, message: types.Message):
        """Handle /audio command - set audio-only mode."""
        from ..bot.handlers import get_handlers

        lang = self._lang(message)
        user_id = message.from_user.id
        handlers = get_handlers(self.bot)
        user_state = handlers.get_user_state(user_id)
        user_state.preferred_format = MediaFormat.AUDIO

        await message.answer(t("audio_enabled", lang))

    async def cmd_video(self, message: types.Message):
        """Handle /video command - set video mode."""
        from ..bot.handlers import get_handlers

        lang = self._lang(message)
        user_id = message.from_user.id
        handlers = get_handlers(self.bot)
        user_state = handlers.get_user_state(user_id)
        user_state.preferred_format = MediaFormat.VIDEO

        await message.answer(t("video_enabled", lang))

    async def cmd_cancel(self, message: types.Message):
        """Handle /cancel command."""
        lang = self._lang(message)
        user_id = message.from_user.id
        args = message.text.split()[1:] if len(message.text.split()) > 1 else []

        if not args:
            await message.answer(t("cancel_usage", lang), parse_mode="HTML")
            return

        task_id = args[0]
        from ..bot.handlers import get_handlers
        success = get_handlers(self.bot).cancel_download(task_id, user_id)

        if success:
            await message.answer(t("cancel_ok", lang, task_id=task_id))
        else:
            await message.answer(t("cancel_fail", lang, task_id=task_id))

    async def cmd_status(self, message: types.Message):
        """Handle /status command."""
        lang = self._lang(message)
        user_id = message.from_user.id
        summary = self.queue.get_status_summary(user_id, lang=lang)

        await message.answer(t("status_header", lang, summary=summary))

    async def cmd_minimal(self, message: types.Message):
        """Handle /minimal command - toggle minimal UI mode for this chat.

        In minimal mode, downloads produce no queued/progress/"Done!" status
        messages and the uploaded media carries no title/source-URL caption —
        just the file itself. Failures are still reported.
        """
        from ..services.minimal_store import get_minimal_store

        lang = self._lang(message)
        store = get_minimal_store()
        chat_id = message.chat.id
        args = message.text.split()[1:] if len(message.text.split()) > 1 else []

        if not args:
            enabled = store.contains(chat_id)
            state = t("minimal_state_on" if enabled else "minimal_state_off", lang)
            await message.answer(t("minimal_status", lang, state=state))
            return

        choice = args[0].lower()
        if choice in ("on", "开", "开启"):
            enabled = True
        elif choice in ("off", "关", "关闭"):
            enabled = False
        else:
            await message.answer(t("minimal_usage", lang))
            return

        store.set(chat_id, enabled)
        await message.answer(t("minimal_on" if enabled else "minimal_off", lang))

    async def cmd_topic(self, message: types.Message):
        """Handle /topic — restrict the bot to one forum topic in this group.

        /topic lock, sent from inside the desired topic, confines the bot to
        that topic in this chat; every other topic (including "General") is
        then ignored. /topic unlock lifts it. /topic itself is always
        reachable regardless of the current lock, so a chat can't get stuck.
        """
        from ..services.topic_lock import get_topic_lock_store

        lang = self._lang(message)
        chat = message.chat
        if chat.type not in ("group", "supergroup"):
            await message.answer(t("topic_group_only", lang))
            return

        store = get_topic_lock_store()
        args = message.text.split()[1:] if len(message.text.split()) > 1 else []
        action = args[0].lower() if args else "status"

        if action == "lock":
            if not message.is_topic_message:
                await message.answer(t("topic_lock_outside", lang))
                return
            store.set(chat.id, message.message_thread_id)
            await message.answer(
                t("topic_locked", lang, topic_id=message.message_thread_id)
            )
        elif action == "unlock":
            store.clear(chat.id)
            await message.answer(t("topic_unlocked", lang))
        elif action == "status":
            locked = store.get(chat.id)
            if locked is None:
                await message.answer(t("topic_status_none", lang))
            else:
                await message.answer(t("topic_status_locked", lang, topic_id=locked))
        else:
            await message.answer(t("topic_usage", lang))

    async def cmd_formats(self, message: types.Message):
        """Handle /formats — show an inline quality picker for a URL."""
        from ..bot.handlers import get_handlers
        from ..bot.quality import get_quality_choices

        lang = self._lang(message)
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2:
            await message.answer(t("formats_usage", lang), parse_mode="HTML")
            return

        url = parts[1].strip()
        handlers = get_handlers(self.bot)

        if not handlers.downloader.validate_url(url):
            await message.answer(t("invalid_url", lang))
            return

        token = handlers.stash_url(url)
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=f"q:{token}:{value}")]
            for label, value in get_quality_choices(lang)
        ])
        await message.answer(t("choose_quality", lang), reply_markup=keyboard)

    async def cmd_lang(self, message: types.Message):
        """Handle /lang — switch bot UI language (English / Chinese) for this chat."""
        lang_store = get_language_store()
        chat_id = message.chat.id
        current = lang_store.get(chat_id)
        args = message.text.split()[1:] if len(message.text.split()) > 1 else []

        if not args:
            keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text=("✅ 🇬🇧 English" if current == "en" else "🇬🇧 English"),
                    callback_data="lang:en",
                ),
                InlineKeyboardButton(
                    text=("✅ 🇨🇳 中文" if current == "zh" else "🇨🇳 中文"),
                    callback_data="lang:zh",
                ),
            ]])
            await message.answer(
                t("lang_prompt", current),
                parse_mode="HTML",
                reply_markup=keyboard,
            )
            return

        chosen = normalize_language(args[0])
        if not chosen:
            await message.answer(t("lang_usage", current))
            return

        lang_store.set(chat_id, chosen)
        await sync_chat_commands(self.bot, chat_id, chosen)
        await message.answer(t("lang_switched", chosen), parse_mode="HTML")
