"""Tests for URL extraction and shared handler state."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot.handlers import BotHandlers, get_handlers
from src.downloaders.ytdlp import DownloadResult
from src.types.download import DownloadStatus
from src.types.download import MediaFormat


@pytest.fixture
def handlers():
    # Bot is only used by the uploader, not by extract_urls
    return BotHandlers(bot=MagicMock())


class TestGetHandlersSingleton:
    def test_returns_same_instance(self):
        bot = MagicMock()
        assert get_handlers(bot) is get_handlers(bot)

    def test_format_preference_persists_across_calls(self):
        # /audio sets the preference on one retrieval...
        get_handlers(MagicMock()).get_user_state(42).preferred_format = MediaFormat.AUDIO
        # ...and the next message (a fresh get_handlers call) must still see it
        assert get_handlers(MagicMock()).get_user_state(42).preferred_format == MediaFormat.AUDIO


class TestCancelDownload:
    async def test_cancel_stops_running_task(self, handlers):
        import asyncio

        task, _ = await handlers.queue.add_task(user_id=7, url="https://a")

        async def long_running():
            await asyncio.sleep(30)

        bg = asyncio.create_task(long_running())
        handlers._running_tasks[task.task_id] = bg

        assert handlers.cancel_download(task.task_id, user_id=7) is True
        await asyncio.sleep(0)  # let the cancellation propagate
        assert bg.cancelled()

        from src.types.download import DownloadStatus
        assert handlers.queue.get_task_by_id(task.task_id).status == DownloadStatus.CANCELLED

    async def test_cancel_rejects_non_owner(self, handlers):
        task, _ = await handlers.queue.add_task(user_id=7, url="https://a")
        assert handlers.cancel_download(task.task_id, user_id=999) is False


class TestUploadHeartbeat:
    async def test_emits_uploading_with_size(self, handlers):
        import asyncio
        calls = []

        async def fake_edit(chat_id, message_id, text):
            calls.append(text)

        handlers._update_status_message = fake_edit
        hb = asyncio.create_task(
            handlers._upload_heartbeat(1, 2, "abc123", 240 * 1024 * 1024)
        )
        await asyncio.sleep(0.05)
        hb.cancel()
        try:
            await hb
        except asyncio.CancelledError:
            pass
        assert calls and "Uploading" in calls[0] and "240 MB" in calls[0]


class TestMultiMediaUpload:
    async def test_old_video_cache_entry_is_refreshed(self, handlers, tmp_path):
        handlers.settings.temp_dir = tmp_path
        handlers.cleanup.temp_base = tmp_path

        task, _ = await handlers.queue.add_task(
            user_id=7, url="https://x.com/user/status/old-cache"
        )
        handlers.cache.put(
            task.url,
            task.preferred_format.value,
            {"kind": "video", "file_id": "old-video", "duration": 99},
        )

        clip = tmp_path / "clip.mp4"
        clip.write_bytes(b"video")
        handlers.downloader.download_many = AsyncMock(
            return_value=[
                DownloadResult(
                    success=True,
                    output_path=clip,
                    file_size=5,
                    title="clip",
                    platform="twitter",
                )
            ]
        )
        uploaded_message = SimpleNamespace(
            audio=None,
            video=SimpleNamespace(
                file_id="new-video", duration=99, width=1920, height=1080
            ),
            document=None,
        )
        handlers.uploader.upload_media = AsyncMock(return_value=uploaded_message)

        await handlers._process_download_task(
            task, chat_id=1, status_msg_id=None, minimal=True
        )

        handlers.downloader.download_many.assert_awaited_once()
        assert handlers.uploader.upload_media.await_count == 1

    async def test_process_download_uploads_every_result(self, handlers, tmp_path):
        handlers.settings.temp_dir = tmp_path
        handlers.cleanup.temp_base = tmp_path

        task, _ = await handlers.queue.add_task(
            user_id=7, url="https://x.com/user/status/123"
        )
        task.platform = "twitter"

        first = tmp_path / "first.mp4"
        second = tmp_path / "second.mp4"
        handlers.downloader.download_many = AsyncMock(
            return_value=[
                DownloadResult(
                    success=True,
                    output_path=first,
                    file_size=10,
                    title="first",
                    platform="twitter",
                ),
                DownloadResult(
                    success=True,
                    output_path=second,
                    file_size=20,
                    title="second",
                    platform="twitter",
                ),
            ]
        )
        uploaded_message = SimpleNamespace(
            audio=None,
            video=SimpleNamespace(file_id="cached-video", duration=0),
            document=None,
        )
        handlers.uploader.upload_media = AsyncMock(return_value=uploaded_message)

        await handlers._process_download_task(
            task, chat_id=1, status_msg_id=None, minimal=True
        )

        assert handlers.uploader.upload_media.await_count == 2
        uploaded_paths = [
            call.kwargs["file_path"]
            for call in handlers.uploader.upload_media.await_args_list
        ]
        assert uploaded_paths == [first, second]
        assert task.status == DownloadStatus.COMPLETED

    async def test_passes_photo_media_kind_to_uploader(self, handlers, tmp_path):
        handlers.settings.temp_dir = tmp_path
        handlers.cleanup.temp_base = tmp_path

        task, _ = await handlers.queue.add_task(
            user_id=7, url="https://x.com/user/status/1"
        )
        photo = tmp_path / "photo.jpg"
        photo.write_bytes(b"photo")
        handlers.downloader.download_many = AsyncMock(
            return_value=[
                DownloadResult(
                    success=True,
                    output_path=photo,
                    file_size=5,
                    title="photo",
                    platform="twitter",
                    media_kind="photo",
                    source_order=1,
                )
            ]
        )
        uploaded_message = SimpleNamespace(
            audio=None,
            video=None,
            photo=[SimpleNamespace(file_id="cached-photo")],
            document=None,
        )
        handlers.uploader.upload_media = AsyncMock(return_value=uploaded_message)

        await handlers._process_download_task(
            task, chat_id=1, status_msg_id=None, minimal=True
        )

        assert handlers.uploader.upload_media.await_args.kwargs["media_kind"] == "photo"

    async def test_uploads_and_caches_mixed_instagram_carousel(self, handlers, tmp_path):
        handlers.settings.temp_dir = tmp_path
        handlers.cleanup.temp_base = tmp_path

        task, _ = await handlers.queue.add_task(
            user_id=7, url="https://www.instagram.com/p/ABC123/"
        )
        task.platform = "instagram"
        photo = tmp_path / "one.jpg"
        video = tmp_path / "two.mp4"
        photo.write_bytes(b"photo")
        video.write_bytes(b"video")

        handlers.downloader.download_many = AsyncMock(
            return_value=[
                DownloadResult(
                    success=True,
                    output_path=photo,
                    file_size=5,
                    title="trip",
                    platform="instagram",
                    media_kind="photo",
                    source_order=1,
                ),
                DownloadResult(
                    success=True,
                    output_path=video,
                    file_size=5,
                    title="trip",
                    platform="instagram",
                    media_kind="video",
                    source_order=2,
                ),
            ]
        )
        photo_msg = SimpleNamespace(
            audio=None,
            video=None,
            photo=[SimpleNamespace(file_id="ig-photo-1")],
            document=None,
        )
        video_msg = SimpleNamespace(
            audio=None,
            video=SimpleNamespace(file_id="ig-video-2", duration=12, width=1080, height=1920),
            photo=None,
            document=None,
        )
        handlers.uploader.upload_media = AsyncMock(side_effect=[photo_msg, video_msg])

        await handlers._process_download_task(
            task, chat_id=1, status_msg_id=None, minimal=True
        )

        assert [
            call.kwargs["media_kind"]
            for call in handlers.uploader.upload_media.await_args_list
        ] == ["photo", "video"]
        cached = handlers.cache.get(task.url, task.preferred_format.value)
        assert cached is not None
        assert cached["kind"] == "batch"
        assert [item["kind"] for item in cached["items"]] == ["photo", "video"]
        assert task.status == DownloadStatus.COMPLETED


class TestExtractUrls:
    def test_single_url(self, handlers):
        assert handlers.extract_urls("https://youtube.com/watch?v=x") == [
            "https://youtube.com/watch?v=x"
        ]

    def test_url_within_text(self, handlers):
        urls = handlers.extract_urls("check this https://x.com/a out")
        assert urls == ["https://x.com/a"]

    def test_multiple_urls(self, handlers):
        urls = handlers.extract_urls("https://a.com/1 https://b.com/2")
        assert urls == ["https://a.com/1", "https://b.com/2"]

    def test_trailing_punctuation_stripped(self, handlers):
        assert handlers.extract_urls("see https://x.com/a.") == ["https://x.com/a"]

    def test_no_urls(self, handlers):
        assert handlers.extract_urls("just some text") == []

    def test_empty(self, handlers):
        assert handlers.extract_urls("") == []

    def test_overlong_url_rejected(self, handlers):
        assert handlers.extract_urls("https://x.com/" + "a" * 3000) == []
