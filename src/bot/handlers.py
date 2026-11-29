"""Telegram bot handlers for download processing."""

import asyncio
import re
import time
import uuid
from typing import Optional

from aiogram import Bot, types
from aiogram.exceptions import TelegramAPIError

from ..config import get_settings
from ..downloaders import YtDlpDownloader
from ..downloaders.ytdlp import friendly_error, render_progress_bar
from ..i18n import format_label, normalize_language, t
from ..queue import get_queue_manager
from ..services.cleanup import get_cleanup_service
from ..services.language_store import get_language_store
from ..services.media_cache import get_media_cache, video_dimensions_are_known
from ..services.minimal_store import get_minimal_store
from ..services.uploader import UploaderService, cache_entry_from_message
from ..types.download import DownloadStatus, MediaFormat
from ..utils.logger import get_logger

logger = get_logger()

# How often the upload heartbeat refreshes the status message (seconds).
_UPLOAD_HEARTBEAT_INTERVAL = 3.0


class DownloadState:
    """User state for download operations."""

    # Per-user format preference
    preferred_format: MediaFormat = MediaFormat.AUTO

    # Track current task being processed
    current_task_id: Optional[str] = None


class BotHandlers:
    """Handlers for bot commands and messages."""

    def __init__(self, bot: Bot):
        self.bot = bot
        self.settings = get_settings()
        self.queue = get_queue_manager()
        self.cleanup = get_cleanup_service()
        self.cache = get_media_cache()
        self.minimal_store = get_minimal_store()
        self.language_store = get_language_store()
        self.downloader = YtDlpDownloader()
        self.uploader = UploaderService(bot)
        self._user_states: dict[int, DownloadState] = {}
        # task_id -> the background asyncio.Task running the download, so /cancel
        # can actually stop in-flight work (not just flip a status flag).
        self._running_tasks: dict[str, asyncio.Task] = {}
        # short token -> URL, for the inline quality picker (callback_data is
        # capped at 64 bytes, so the URL can't ride along in it).
        self._pending: dict[str, str] = {}
        # Lazily fetched and cached; used to detect @mentions of the bot.
        self._bot_username: Optional[str] = None

    def stash_url(self, url: str) -> str:
        """Store a URL for the quality picker and return a short token."""
        if len(self._pending) > 500:  # crude bound; tokens are short-lived
            self._pending.clear()
        token = uuid.uuid4().hex[:10]
        self._pending[token] = url
        return token

    async def on_quality_choice(self, callback) -> None:
        """Handle an inline quality-picker button press."""
        from .quality import is_valid_choice, quality_params

        picker_msg = callback.message
        lang = self.language_store.get(picker_msg.chat.id)
        data = callback.data or ""
        parts = data.split(":")  # q:<token>:<choice>
        token = parts[1] if len(parts) > 1 else ""
        choice = parts[2] if len(parts) > 2 else ""
        url = self._pending.pop(token, None)

        if not url or not is_valid_choice(choice):
            await callback.answer(t("picker_expired", lang), show_alert=True)
            return

        await callback.answer()
        preferred_format, max_height = quality_params(choice)
        label = f"{max_height}p" if max_height else format_label(preferred_format.value, lang)
        try:
            await picker_msg.edit_text(t("quality_selected", lang, label=label))
        except TelegramAPIError:
            pass
        thread_id = picker_msg.message_thread_id if picker_msg.is_topic_message else None
        await self.enqueue_download(
            chat_id=picker_msg.chat.id,
            user_id=callback.from_user.id,
            url=url,
            preferred_format=preferred_format,
            max_height=max_height,
            message_thread_id=thread_id,
        )

    async def on_language_choice(self, callback) -> None:
        """Handle an inline /lang switcher button press (``lang:en`` / ``lang:zh``)."""
        from ..commands.handlers import sync_chat_commands

        msg = callback.message
        chat_id = msg.chat.id
        data = callback.data or ""
        parts = data.split(":", 1)
        chosen = normalize_language(parts[1] if len(parts) > 1 else "")
        if not chosen:
            await callback.answer()
            return

        self.language_store.set(chat_id, chosen)
        await sync_chat_commands(self.bot, chat_id, chosen)
        await callback.answer()
        try:
            await msg.edit_text(t("lang_switched", chosen), parse_mode="HTML")
        except TelegramAPIError:
            pass

    def get_user_state(self, user_id: int) -> DownloadState:
        """Get or create user state."""
        if user_id not in self._user_states:
            self._user_states[user_id] = DownloadState()
        return self._user_states[user_id]

    def extract_urls(self, text: str) -> list[str]:
        """Extract URLs from text."""
        if not text:
            return []

        url_pattern = r"https?://[^\s<>\[\]{}\"|]+"
        urls = re.findall(url_pattern, text)
        return [u.rstrip(".,;:!?") for u in urls if len(u) < 2048]

    async def process_download(self, message: types.Message, url: str):
        """Process a download request from a plain URL message."""
        user_state = self.get_user_state(message.from_user.id)
        thread_id = message.message_thread_id if message.is_topic_message else None
        await self.enqueue_download(
            chat_id=message.chat.id,
            user_id=message.from_user.id,
            url=url,
            preferred_format=user_state.preferred_format,
            message_thread_id=thread_id,
        )

    async def enqueue_download(
        self,
        chat_id: int,
        user_id: int,
        url: str,
        preferred_format: MediaFormat,
        max_height: Optional[int] = None,
        message_thread_id: Optional[int] = None,
    ):
        """Validate, queue, acknowledge, and spawn a background download.

        Shared by the plain-URL path and the inline quality picker.
        ``message_thread_id`` keeps every reply in the forum topic the
        request came from — without it Telegram posts to "General".
        """
        lang = self.language_store.get(chat_id)
        logger.info("Download request received", user_id=user_id, url=url[:80])

        if not self.downloader.validate_url(url):
            await self.bot.send_message(
                chat_id, t("invalid_media_url", lang),
                message_thread_id=message_thread_id,
            )
            return

        platform = self.downloader.detect_platform(url)

        task, error = await self.queue.add_task(
            user_id=user_id,
            url=url,
            preferred_format=preferred_format,
            max_height=max_height,
            lang=lang,
        )
        if not task:
            await self.bot.send_message(chat_id, f"❌ {error}", message_thread_id=message_thread_id)
            return

        task.platform = platform

        minimal = self.minimal_store.contains(chat_id)
        status_msg_id: Optional[int] = None
        if not minimal:
            quality = f"{max_height}p" if max_height else format_label(preferred_format.value, lang)
            status_msg = await self.bot.send_message(
                chat_id,
                t(
                    "queued_download",
                    lang,
                    platform=platform,
                    task_id=task.task_id,
                    quality=quality,
                ),
                parse_mode="Markdown",
                message_thread_id=message_thread_id,
            )
            status_msg_id = status_msg.message_id

        logger.download_started(user_id, url, platform, task.task_id)

        # Process download in background; keep a handle so /cancel can stop it.
        bg = asyncio.create_task(
            self._process_download_task(task, chat_id, status_msg_id, minimal, message_thread_id)
        )
        self._running_tasks[task.task_id] = bg
        bg.add_done_callback(
            lambda _t, tid=task.task_id: self._running_tasks.pop(tid, None)
        )

    def cancel_download(self, task_id: str, user_id: int) -> bool:
        """Cancel a queued/running download.

        Marks the task cancelled (ownership-checked by the queue) and, if it's
        already running, cancels its background task so the yt-dlp subprocess is
        killed instead of finishing and uploading anyway.
        """
        if not self.queue.cancel_task(task_id, user_id):
            return False
        bg = self._running_tasks.get(task_id)
        if bg and not bg.done():
            bg.cancel()
        return True

    async def _process_download_task(
        self, task, chat_id: int, status_msg_id: Optional[int], minimal: bool = False,
        message_thread_id: Optional[int] = None,
    ):
        """Background task to process a download.

        In minimal mode ``status_msg_id`` is None: routine progress/status
        edits are skipped and the uploaded media carries no caption, but
        failures are still reported (as a new message, since there's no
        status message to edit).
        """
        user_id = task.user_id
        user_state = self.get_user_state(user_id)
        lang = self.language_store.get(chat_id)

        # Create temp directory
        temp_dir = self.settings.temp_dir / task.task_id
        temp_dir.mkdir(parents=True, exist_ok=True)

        slot_acquired = False
        try:
            # Instant re-send if we've already uploaded this URL+format.
            cached = self.cache.get(task.url, task.preferred_format.value)
            if cached and not video_dimensions_are_known(cached):
                # Entries written before explicit video dimensions were sent
                # can preserve the wrong square presentation ratio forever.
                # Force one fresh upload so the corrected metadata is cached.
                self.cache.evict(task.url, task.preferred_format.value)
                cached = None
            if cached:
                try:
                    msg = await self.uploader.send_cached(
                        chat_id, cached, source_url=task.url, minimal=minimal,
                        message_thread_id=message_thread_id,
                    )
                    if msg:
                        if status_msg_id is not None:
                            await self._update_status_message(
                                chat_id, status_msg_id,
                                t("sent_from_cache", lang, task_id=task.task_id)
                            )
                        self.queue.update_task_status(task.task_id, DownloadStatus.COMPLETED)
                        logger.info("Served from cache", task_id=task.task_id, url=task.url[:80])
                        return
                except Exception as e:
                    # Stale file_id (rare) — drop it and download fresh.
                    logger.info(f"Cached file_id unusable, re-downloading: {e}")
                    self.cache.evict(task.url, task.preferred_format.value)

            # Wait for a global download slot (enforces MAX_PARALLEL_DOWNLOADS).
            if self.queue.slots_busy() and status_msg_id is not None:
                await self._update_status_message(
                    chat_id, status_msg_id,
                    t("waiting_slot", lang, task_id=task.task_id)
                )
            await self.queue.acquire_slot()
            slot_acquired = True

            # The user may have cancelled while we waited for a slot.
            if task.status == DownloadStatus.CANCELLED:
                return

            # Update status
            task.status = DownloadStatus.DOWNLOADING
            if status_msg_id is not None:
                await self._update_status_message(
                    chat_id, status_msg_id,
                    t("downloading", lang, task_id=task.task_id)
                )

            # Live progress (edits the same status message, throttled in the
            # downloader). Works the same in DMs and groups. No-op in minimal
            # mode, where there's no status message to update.
            async def on_progress(info):
                if status_msg_id is None:
                    return
                if info.get("stage") == "process":
                    await self._update_status_message(
                        chat_id, status_msg_id,
                        t("processing", lang, task_id=task.task_id)
                    )
                    return
                bar = render_progress_bar(info["percent"])
                meta = " · ".join(
                    p for p in (
                        info["speed"],
                        t("eta_prefix", lang, eta=info["eta"]) if info["eta"] else "",
                    ) if p
                )
                text = t(
                    "downloading_bar", lang, bar=bar, percent_str=info["percent_str"]
                ).rstrip()
                if meta:
                    text += f"\n{meta}"
                text += t("task_footer", lang, task_id=task.task_id)
                await self._update_status_message(chat_id, status_msg_id, text)

            # Download. A single URL can produce several media files (notably
            # an X post with multiple videos), so keep the complete result list.
            results = await self.downloader.download_many(
                url=task.url,
                output_dir=temp_dir,
                preferred_format=task.preferred_format,
                progress_callback=on_progress,
                max_height=task.max_height,
            )

            successful_results = [result for result in results if result.success]
            if not successful_results:
                result = results[0] if results else None
                error = result.error if result else t("no_media_downloaded", lang)
                await self._notify_error(
                    chat_id, status_msg_id,
                    t("download_failed", lang, reason=friendly_error(error, lang=lang)),
                    message_thread_id,
                )
                self.queue.update_task_status(
                    task.task_id,
                    DownloadStatus.FAILED,
                    error_message=error,
                )
                logger.download_failed(user_id, task.url, task.platform, task.task_id, error)
                return

            # Update with the first result for the queue's legacy single-path
            # fields; the total size covers all files in the task.
            first_result = successful_results[0]
            task.output_path = first_result.output_path
            task.file_size = sum(result.file_size for result in successful_results)
            task.status = DownloadStatus.PROCESSING

            # Upload every result in order. The Bot API exposes no upload-
            # progress callback, so run a heartbeat for each file while it is
            # in flight. Skipped in minimal mode: no status message to update.
            uploaded_entries = []
            upload_failures = []
            for result in successful_results:
                hb = (
                    asyncio.create_task(
                        self._upload_heartbeat(
                            chat_id, status_msg_id, task.task_id, result.file_size, lang=lang
                        )
                    )
                    if status_msg_id is not None
                    else None
                )
                try:
                    upload_result = await self.uploader.upload_media(
                        chat_id=chat_id,
                        file_path=result.output_path,
                        media_format=task.preferred_format,
                        media_kind=result.media_kind,
                        title=result.title,
                        performer=result.performer,
                        duration=result.duration,
                        thumbnail_path=result.thumbnail_path,
                        source_url=task.url,
                        minimal=minimal,
                        message_thread_id=message_thread_id,
                    )
                finally:
                    if hb is not None:
                        hb.cancel()

                if upload_result:
                    entry = cache_entry_from_message(upload_result)
                    if entry is not None:
                        entry["title"] = entry.get("title") or result.title or ""
                        if result.performer and not entry.get("performer"):
                            entry["performer"] = result.performer
                        if result.duration and not entry.get("duration"):
                            entry["duration"] = int(result.duration)
                        uploaded_entries.append(entry)
                else:
                    upload_failures.append(result)

            total_size = sum(result.file_size for result in successful_results)
            if not upload_failures:
                if status_msg_id is not None:
                    suffix = (
                        t("done_media_files", lang, count=len(successful_results))
                        if len(successful_results) > 1
                        else first_result.output_path.name
                    )
                    await self._update_status_message(
                        chat_id, status_msg_id,
                        t(
                            "done_summary",
                            lang,
                            suffix=suffix,
                            size_mb=total_size / (1024 * 1024),
                        )
                    )
                self.queue.update_task_status(
                    task.task_id,
                    DownloadStatus.COMPLETED,
                    str(first_result.output_path),
                    total_size,
                )
                # Cache one entry for a normal download and a batch entry for
                # multi-media posts so repeat requests resend every uploaded file.
                if uploaded_entries:
                    cache_entry = (
                        uploaded_entries[0]
                        if len(uploaded_entries) == 1
                        else {"kind": "batch", "items": uploaded_entries}
                    )
                    self.cache.put(task.url, task.preferred_format.value, cache_entry)
                logger.download_completed(
                    user_id, task.url, task.platform,
                    task.task_id, total_size,
                    task.duration or 0,
                )
            else:
                size_mb = total_size / (1024 * 1024)
                limit_mb = self.settings.upload_limit_mb
                error_msg = t(
                    "upload_partial_fail",
                    lang,
                    uploaded=len(successful_results) - len(upload_failures),
                    total=len(successful_results),
                    size_mb=size_mb,
                )
                if size_mb > limit_mb:
                    error_msg += t("upload_exceeds_limit", lang, limit_mb=limit_mb)
                    if limit_mb == 50:
                        error_msg += t("upload_local_api_hint", lang)
                else:
                    error_msg += t("upload_rejected", lang)
                await self._notify_error(chat_id, status_msg_id, error_msg, message_thread_id)
                self.queue.update_task_status(
                    task.task_id,
                    DownloadStatus.FAILED,
                    error_message=f"Upload failed ({size_mb:.1f}MB)",
                )

        except asyncio.CancelledError:
            # /cancel: the download subprocess is killed downstream. Report and
            # re-raise so the cancellation isn't swallowed.
            self.queue.update_task_status(task.task_id, DownloadStatus.CANCELLED)
            await self._notify_error(
                chat_id, status_msg_id, t("cancelled", lang, task_id=task.task_id),
                message_thread_id,
            )
            raise

        except Exception as e:
            logger.error(f"Download task error: {e}", task_id=task.task_id)
            self.queue.update_task_status(
                task.task_id,
                DownloadStatus.FAILED,
                error_message=str(e),
            )
            await self._notify_error(
                chat_id, status_msg_id, t("generic_error", lang, error=str(e)[:500]),
                message_thread_id,
            )

        finally:
            # Release the global slot if we took one, then clean up temp files.
            if slot_acquired:
                self.queue.release_slot()
            success, count = self.cleanup.cleanup_task_dir(temp_dir)
            logger.cleanup_completed(task.task_id, success, count)

    async def _upload_heartbeat(
        self, chat_id, status_msg_id, task_id, size_bytes, lang: str = "en"
    ):
        """Edit the status message with elapsed time + size while uploading.

        The Bot API gives no upload-progress callback, so this is a liveness
        indicator (not a real %). Cancelled by the caller when the upload ends.
        """
        size_mb = size_bytes / (1024 * 1024)
        start = time.monotonic()
        while True:
            elapsed = int(time.monotonic() - start)
            suffix = f" {elapsed}s" if elapsed else ""
            await self._update_status_message(
                chat_id, status_msg_id,
                t(
                    "uploading_heartbeat",
                    lang,
                    suffix=suffix,
                    size_mb=size_mb,
                    task_id=task_id,
                )
            )
            await asyncio.sleep(_UPLOAD_HEARTBEAT_INTERVAL)

    async def _update_status_message(self, chat_id: int, message_id: int, text: str):
        """Edit status message."""
        try:
            await self.bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                parse_mode="Markdown",
            )
        except TelegramAPIError:
            pass

    async def _notify_error(
        self, chat_id: int, status_msg_id: Optional[int], text: str,
        message_thread_id: Optional[int] = None,
    ):
        """Report a failure: edit the status message if one exists, else send
        a new one. Failures are surfaced even in minimal mode, where there's
        no status message to reuse."""
        if status_msg_id is not None:
            await self._update_status_message(chat_id, status_msg_id, text)
            return
        try:
            await self.bot.send_message(
                chat_id, text, parse_mode="Markdown", message_thread_id=message_thread_id
            )
        except TelegramAPIError:
            pass

    async def _get_bot_username(self) -> str:
        """Fetch and cache the bot's @username, for detecting mentions."""
        if self._bot_username is None:
            me = await self.bot.get_me()
            self._bot_username = me.username or ""
        return self._bot_username

    async def _is_addressed(self, message: types.Message) -> bool:
        """Whether the bot was called out directly: a reply to one of its own
        messages, or an @mention — as opposed to ordinary group chatter."""
        reply = message.reply_to_message
        if reply is not None and reply.from_user is not None and reply.from_user.id == self.bot.id:
            return True

        if not message.entities or not message.text:
            return False
        username = await self._get_bot_username()
        if not username:
            return False
        mention = f"@{username}".lower()
        return any(
            e.type == "mention" and message.text[e.offset:e.offset + e.length].lower() == mention
            for e in message.entities
        )

    async def handle_message(self, message: types.Message):
        """Handle regular messages with URLs."""
        urls = self.extract_urls(message.text)
        if urls:
            for url in urls[:3]:  # Limit to 3 URLs per message
                await self.process_download(message, url)
            return

        # No URL: in a group, only nudge back if directly addressed (reply or
        # @mention) — otherwise stay silent so ordinary chatter isn't spammed.
        # DMs are always meant for the bot, so always nudge there.
        if message.chat.type != "private" and not await self._is_addressed(message):
            return

        lang = self.language_store.get(message.chat.id)
        await message.answer(t("nudge_send_url", lang))

    async def handle_format_command(self, message: types.Message):
        """Handle /formats command to show available formats."""
        lang = self.language_store.get(message.chat.id)
        urls = self.extract_urls(message.text)
        if not urls:
            await message.answer(t("formats_cmd_usage", lang))
            return

        url = urls[0]
        status_msg = await message.answer(t("fetching_formats", lang))

        formats = await self.downloader.get_formats(url)

        if not formats:
            await self.bot.edit_message_text(
                chat_id=message.chat.id,
                message_id=status_msg.message_id,
                text=t("formats_fetch_failed", lang),
            )
            return

        output = self.downloader.format_formats_list(formats)
        await self.bot.edit_message_text(
            chat_id=message.chat.id,
            message_id=status_msg.message_id,
            text=f"```\n{output}\n```",
            parse_mode="Markdown",
        )


_handlers: Optional["BotHandlers"] = None


def get_handlers(bot: Bot) -> BotHandlers:
    """Return the shared handlers instance.

    Must be a singleton: per-user state (e.g. the /audio vs /video format
    preference in ``_user_states``) has to survive across messages. Creating a
    new instance per message would reset every preference before the next
    message arrives.
    """
    global _handlers
    if _handlers is None:
        _handlers = BotHandlers(bot)
    return _handlers
