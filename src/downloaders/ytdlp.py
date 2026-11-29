"""yt-dlp downloader implementation."""

import asyncio
import json
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

import aiohttp

from ..config import get_settings
from ..types.download import MediaFormat
from ..utils.logger import get_logger

logger = get_logger()

# Per-connection network stall timeout (seconds). Distinct from the total
# DOWNLOAD_TIMEOUT, which bounds the whole yt-dlp run.
_SOCKET_TIMEOUT = 60

# One representative, current desktop UA per browser family. These don't need
# to match the user's *exact* installed version — sites checking UA/cookie
# consistency are looking at browser family + OS class, not a byte-perfect
# version match. Keep these roughly current (bump every few months).
_BROWSER_USER_AGENTS = {
    "chrome": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "firefox": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:130.0) "
        "Gecko/20100101 Firefox/130.0"
    ),
    "edge": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36 Edg/128.0.0.0"
    ),
    "safari": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/17.5 Safari/605.1.15"
    ),
    "brave": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "opera": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36 OPR/114.0.0.0"
    ),
    "chromium": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
}
# Used when no cookies are involved, or browser_name isn't recognized — a
# generic modern Chrome UA is the safest no-signal default since it's the
# most common browser and least likely to look anomalous on its own.
_DEFAULT_USER_AGENT = _BROWSER_USER_AGENTS["chrome"]

# Extra attempts for a transient connectivity error before giving up (or
# falling back to a proxy). Each attempt is a fresh yt-dlp process, so it
# re-resolves DNS from scratch — useful when a site resolves to a pool of
# several IPs and only some of them are actually reachable.
_CONNECTIVITY_RETRY_ATTEMPTS = 3

# Live-progress wiring. yt-dlp prints one PROG line per update (--newline +
# --progress-template); we parse it and throttle callbacks so message edits
# stay well under Telegram's rate limit.
_PROGRESS_PREFIX = "PROG|"
_PROGRESS_TEMPLATE = (
    "download:" + _PROGRESS_PREFIX
    + "%(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s"
)
_PROGRESS_MIN_INTERVAL = 3.0  # seconds between progress callbacks
_PCT_RE = re.compile(r"([\d.]+)%")

# yt-dlp stderr markers that mean it has finished downloading and is now
# post-processing (merging streams, recoding, embedding art) — no % for these.
_POSTPROCESS_MARKERS = (
    "[Merger]", "[VideoConvertor]", "[ExtractAudio]", "[Recode",
    "[EmbedThumbnail]", "[Metadata]", "[ThumbnailsConvertor]",
    "Merging formats", "Converting",
)

_PHOTO_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}
_TWITTER_PHOTO_EXTENSIONS = _PHOTO_EXTENSIONS
_TWITTER_VIDEO_KINDS = {"video", "animated_gif"}
_VIDEO_EXTENSIONS = {"mp4", "mkv", "webm", "mov", "m4v"}

# Match a specific Instagram post, reel, TV video, share link, or single story
# (excluding user profiles, tag pages, and full story/highlight trays so we
# never scrape an entire account).
_INSTAGRAM_SINGLE_POST_RE = re.compile(
    r"https?://(?:[\w-]+\.)?(?:instagram\.com|instagr\.am)"
    r"/(?:"
    r"share(?:/(?:p|tv|reels?))?/[^/?#]+"
    r"|(?:[^/?#]+/)?(?:p|tv|reels?(?!/audio(?:/|$)))/[^/?#]+"
    r"|stories/(?!highlights/)[^/?#]+/\d+"
    r")",
    re.IGNORECASE,
)


def parse_progress_line(line: str) -> Optional[dict]:
    """Parse a yt-dlp PROG line into {percent, percent_str, speed, eta}.

    Returns None for any line that isn't a progress update.
    """
    if not line.startswith(_PROGRESS_PREFIX):
        return None
    parts = line.split("|")
    pct_str = parts[1].strip() if len(parts) > 1 else ""
    speed = parts[2].strip() if len(parts) > 2 else ""
    eta = parts[3].strip() if len(parts) > 3 else ""
    m = _PCT_RE.search(pct_str)
    percent = float(m.group(1)) if m else None
    return {"percent": percent, "percent_str": pct_str, "speed": speed, "eta": eta}


def render_progress_bar(percent: Optional[float], width: int = 10) -> str:
    """Render a ``█/░`` bar for a 0–100 percentage (None → empty bar)."""
    pct = 0.0 if percent is None else max(0.0, min(100.0, percent))
    filled = int(pct / 100 * width)
    return "█" * filled + "░" * (width - filled)


# Substring (lowercased) → (English hint, Chinese hint). First match wins.
_ERROR_HINTS = (
    (
        "sign in to confirm your age",
        "🔞 Age-restricted — set a COOKIES_FILE from a logged-in account.",
        "🔞 内容受年龄限制 — 请配置已登录账号的 COOKIES_FILE。",
    ),
    (
        "confirm you're not a bot",
        "🤖 This site wants a logged-in session — set a COOKIES_FILE.",
        "🤖 站点要求人机验证/登录态 — 请配置已登录账号的 COOKIES_FILE。",
    ),
    (
        "private video",
        "🔒 This video is private.",
        "🔒 该视频为私密内容，无法访问。",
    ),
    (
        "members-only",
        "🔒 Members-only content — needs a subscribed account's cookies.",
        "🔒 仅限会员内容 — 需要已订阅账号的 cookies。",
    ),
    (
        "login required",
        "🔑 Login required — set a COOKIES_FILE from a logged-in account.",
        "🔑 需要登录 — 请配置已登录账号的 COOKIES_FILE。",
    ),
    (
        "you need to log in",
        "🔑 Login required — set a COOKIES_FILE from a logged-in account.",
        "🔑 需要登录 — 请配置已登录账号的 COOKIES_FILE。",
    ),
    (
        "redirect to login",
        "🔑 Login required — set a COOKIES_FILE from a logged-in account.",
        "🔑 需要登录 — 请配置已登录账号的 COOKIES_FILE。",
    ),
    (
        "redirect to challenge",
        "🤖 This site wants a logged-in session — set a COOKIES_FILE.",
        "🤖 站点触发安全验证 — 请配置已登录账号的 COOKIES_FILE。",
    ),
    (
        "exceeded the rate-limit",
        "🔑 Rate-limited for anonymous access — set a COOKIES_FILE from a logged-in account.",
        "🔑 匿名访问已触发限流 — 请配置已登录账号的 COOKIES_FILE。",
    ),
    (
        "empty media response",
        "🔑 Instagram returned no media — this post may require a COOKIES_FILE from a logged-in account.",
        "🔑 Instagram 未返回媒体数据 — 该帖子可能需要配置已登录账号的 COOKIES_FILE。",
    ),
    (
        "there is no video in this post",
        "🖼️ This post contains no video — install gallery-dl (and set COOKIES_FILE if needed) for image posts.",
        "🖼️ 该帖子不含视频 — 下载图片帖需确保已安装 gallery-dl（必要时配置 COOKIES_FILE）。",
    ),
    (
        "only available for registered",
        "🔑 Registered users only — set a COOKIES_FILE.",
        "🔑 仅限注册用户查看 — 请配置 COOKIES_FILE。",
    ),
    (
        "requested format is not available",
        "🎚️ That quality isn't available — try another via /formats.",
        "🎚️ 请求的画质不可用 — 请使用 /formats 选择其他画质。",
    ),
    (
        "video unavailable",
        "🚫 The video is unavailable (removed or not public).",
        "🚫 视频不可用（可能已删除或未公开）。",
    ),
    (
        "unsupported url",
        "🤔 That link isn't a supported media URL.",
        "🤔 暂不支持该链接。",
    ),
    (
        "unable to extract",
        "🤔 Couldn't read that page — the link may be wrong or unsupported.",
        "🤔 无法解析该页面 — 链接可能无效或暂不支持。",
    ),
    (
        "http error 404",
        "🚫 Not found (404) — the link may be dead.",
        "🚫 未找到资源（404）— 链接可能已失效。",
    ),
    (
        "http error 403",
        "⛔ Access denied (403) — may need cookies or a different region.",
        "⛔ 访问被拒绝（403）— 可能需要配置 cookies 或切换代理地区。",
    ),
    (
        "unable to download webpage",
        "🌐 Network hiccup reaching the site — try again.",
        "🌐 访问目标站点时网络异常 — 请稍后重试。",
    ),
)


def friendly_error(raw: str, lang: str = "en") -> str:
    """Map a raw yt-dlp error to a short, actionable hint.

    Falls back to a trimmed version of the raw error when nothing matches.
    """
    is_zh = (lang or "").lower().startswith("zh")
    # YouTube returns a curly apostrophe ("you’re") in its anti-bot banner.
    e = (raw or "").replace("\u2019", "'").lower()
    for needle, hint_en, hint_zh in _ERROR_HINTS:
        if needle in e:
            return hint_zh if is_zh else hint_en
    if "geo" in e or "in your country" in e or "in your region" in e:
        return (
            "🌍 内容受地区限制 — 请配置 PROXY_URL 通过其他地区重试。"
            if is_zh
            else "🌍 Region-restricted — set a PROXY_URL to retry through another region."
        )
    cleaned = (raw or "").replace("ERROR:", "").strip()
    if cleaned:
        return cleaned[:300]
    return "下载失败。" if is_zh else "Download failed."


@dataclass
class DownloadResult:
    """Result of a download operation."""

    success: bool
    output_path: Optional[Path] = None
    file_size: int = 0
    title: str = ""
    platform: str = ""
    duration: float = 0.0
    error: str = ""
    performer: str = ""
    thumbnail_path: Optional[Path] = None
    # The Telegram upload type for this downloaded asset. Existing yt-dlp
    # outputs remain videos unless a platform-specific downloader says
    # otherwise.
    media_kind: str = "video"
    # One-based source order when a post contains several media assets. Zero
    # means the source did not expose an ordering value.
    source_order: int = 0


@dataclass(frozen=True)
class TwitterPhoto:
    """One static-photo item reported by gallery-dl for an X post."""

    source_order: int
    filename: str
    extension: str


@dataclass(frozen=True)
class TwitterMediaManifest:
    """Media ordering and photo file names for one X post."""

    title: str = ""
    photos: Tuple[TwitterPhoto, ...] = ()
    video_orders: Tuple[int, ...] = ()


@dataclass(frozen=True)
class InstagramMediaItem:
    """One photo or video item reported for an Instagram post."""

    source_order: int
    filename: str
    extension: str
    media_kind: str = "photo"
    # Direct CDN URL populated when metadata comes from yt-dlp instead of
    # gallery-dl (e.g. public posts without Instagram session cookies).
    download_url: str = ""


@dataclass(frozen=True)
class InstagramMediaManifest:
    """Media ordering and file names for one Instagram post, reel, or story."""

    title: str = ""
    photos: Tuple[InstagramMediaItem, ...] = ()
    videos: Tuple[InstagramMediaItem, ...] = ()
    source: str = "gallery-dl"

    @property
    def video_orders(self) -> Tuple[int, ...]:
        return tuple(video.source_order for video in self.videos)


class YtDlpDownloader:
    """
    yt-dlp-based downloader for media from various platforms.

    Supports:
    - YouTube, SoundCloud, Vimeo, TikTok, Twitter/X, Instagram, Reddit, Twitch
    - Video and audio-only downloads
    - Firefox cookie authentication
    - Progress tracking
    """

    # Platform detection patterns
    PLATFORM_PATTERNS = {
        "youtube": r"(?:youtube\.com|youtu\.be)",
        "soundcloud": r"soundcloud\.com",
        "vimeo": r"vimeo\.com",
        "tiktok": r"tiktok\.com",
        "twitter": r"(?:twitter\.com|x\.com)",
        "instagram": r"(?:instagram\.com|instagr\.am)",
        "reddit": r"reddit\.com",
        "twitch": r"twitch\.tv",
    }

    # Platforms that only ever serve audio — always download as audio so the
    # result is a proper tagged MP3 with cover art, even without /audio mode.
    AUDIO_ONLY_PLATFORMS = {"soundcloud"}

    def __init__(self):
        self.settings = get_settings()
        self._check_yt_dlp()
        # gallery-dl is intentionally optional at runtime: if a bare-Python
        # installation has not installed it yet, existing video downloads must
        # retain their pre-image-support behavior.
        self._gallery_dl_available = shutil.which("gallery-dl") is not None

    def _check_yt_dlp(self):
        """Verify yt-dlp is available."""
        try:
            result = subprocess.run(
                ["yt-dlp", "--version"],
                capture_output=True,
                text=True,
                check=True,
            )
            logger.info(f"yt-dlp version: {result.stdout.strip()}")
        except (subprocess.SubprocessError, FileNotFoundError) as e:
            raise RuntimeError(f"yt-dlp not found or not working: {e}")

    def _cookie_args(self) -> List[str]:
        """yt-dlp cookie flags. A cookies.txt (if present) wins over browser
        cookies; in Docker the file is the only option (no browser)."""
        cookies_file = self.settings.cookies_file
        if cookies_file and Path(cookies_file).exists():
            return ["--cookies", cookies_file]
        if self.settings.use_browser_cookies:
            return ["--cookies-from-browser", self.settings.browser_name]
        return []

    def _gallery_cookie_args(self) -> List[str]:
        """Cookie flags for gallery-dl, matching the active yt-dlp source."""
        cookies_file = self.settings.cookies_file
        if cookies_file and Path(cookies_file).exists():
            return ["--cookies", cookies_file]
        if self.settings.use_browser_cookies:
            return ["--cookies-from-browser", self.settings.browser_name]
        return []

    def _resolve_user_agent(self, use_cookies: bool) -> str:
        """Pick a UA that matches the cookie source browser, if any.

        A UA/cookie mismatch (e.g. Firefox cookies sent with a Chrome UA) is
        an easy signal for sites to flag. Whether cookies come live from
        --cookies-from-browser or from an exported cookies.txt,
        settings.browser_name is the one config value describing which
        browser the identity belongs to, so we key off it directly in both
        cases.
        """
        if not use_cookies or not self._cookie_args():
            return _DEFAULT_USER_AGENT

        browser = (self.settings.browser_name or "").lower()
        return _BROWSER_USER_AGENTS.get(browser, _DEFAULT_USER_AGENT)

    def detect_platform(self, url: str) -> str:
        """Detect platform from URL."""
        for platform, pattern in self.PLATFORM_PATTERNS.items():
            if re.search(pattern, url, re.IGNORECASE):
                return platform
        return "unknown"

    @staticmethod
    def _is_instagram_single_post_url(url: str) -> bool:
        """True if URL targets a single Instagram post, reel, TV video, share link, or story."""
        return bool(_INSTAGRAM_SINGLE_POST_RE.search(url or ""))

    def validate_url(self, url: str) -> bool:
        """Validate if URL is a supported media URL."""
        if not url or not isinstance(url, str):
            return False

        url = url.strip()
        if not url.startswith(("http://", "https://")):
            return False

        # Check length
        if len(url) > 2048:
            return False

        return True

    @staticmethod
    def _parse_twitter_media_manifest(payload: str) -> TwitterMediaManifest:
        """Read gallery-dl's JSON message stream for an X post.

        gallery-dl exposes every X media item in post order via ``num``. Keep
        static photos separate from videos because yt-dlp deliberately omits
        ``photo`` media from its Twitter extractor.
        """
        try:
            messages = json.loads(payload)
        except json.JSONDecodeError:
            return TwitterMediaManifest()

        title = ""
        photos: list[TwitterPhoto] = []
        video_orders: list[int] = []

        if not isinstance(messages, list):
            return TwitterMediaManifest()

        for message in messages:
            if not isinstance(message, list) or not message:
                continue

            message_type = message[0]
            if message_type == 2 and len(message) > 1 and isinstance(message[1], dict):
                title = str(message[1].get("content") or title)
                continue

            if message_type != 3 or len(message) < 3 or not isinstance(message[2], dict):
                continue

            metadata = message[2]
            kind = metadata.get("type")
            order = metadata.get("num")
            if not isinstance(kind, str) or not isinstance(order, int) or order < 1:
                continue

            if kind in _TWITTER_VIDEO_KINDS:
                video_orders.append(order)
                continue

            if kind != "photo":
                continue

            filename = metadata.get("filename")
            extension = metadata.get("extension")
            if not isinstance(filename, str) or not isinstance(extension, str):
                continue
            if not filename or Path(filename).name != filename:
                continue
            extension = extension.lower().lstrip(".")
            if extension not in _TWITTER_PHOTO_EXTENSIONS:
                continue
            photos.append(TwitterPhoto(order, filename, extension))

        return TwitterMediaManifest(
            title=title,
            photos=tuple(sorted(photos, key=lambda photo: photo.source_order)),
            video_orders=tuple(sorted(video_orders)),
        )

    @staticmethod
    def _parse_instagram_media_manifest(payload: str) -> InstagramMediaManifest:
        """Read gallery-dl's JSON message stream for an Instagram post/carousel/story.

        gallery-dl emits each item in carousel order via ``num`` (or omits
        ``num`` for single-item GraphQL posts). Video items carry a truthy
        ``video_url`` (or video extension), while static photos carry an image
        ``extension`` and no ``video_url``.
        """
        try:
            messages = json.loads(payload)
        except json.JSONDecodeError:
            return InstagramMediaManifest()

        if not isinstance(messages, list):
            return InstagramMediaManifest()

        title = ""
        photos: list[InstagramMediaItem] = []
        videos: list[InstagramMediaItem] = []
        fallback_order = 1

        for message in messages:
            if not isinstance(message, list) or not message:
                continue

            message_type = message[0]
            if message_type == 2 and len(message) > 1 and isinstance(message[1], dict):
                desc = message[1].get("description")
                if isinstance(desc, str) and desc.strip():
                    title = desc.strip()
                continue

            if message_type != 3 or len(message) < 3 or not isinstance(message[2], dict):
                continue

            metadata = message[2]
            if not title:
                desc = metadata.get("description")
                if isinstance(desc, str) and desc.strip():
                    title = desc.strip()

            # Skip standalone audio sticker/music tracks if present.
            if metadata.get("audio_url"):
                continue

            raw_order = metadata.get("num")
            if isinstance(raw_order, int) and not isinstance(raw_order, bool) and raw_order >= 1:
                order = raw_order
            else:
                order = fallback_order
            fallback_order = max(fallback_order, order) + 1

            raw_ext = metadata.get("extension")
            extension = raw_ext.lower().lstrip(".") if isinstance(raw_ext, str) else ""
            raw_name = metadata.get("filename")
            safe_name = (
                raw_name
                if isinstance(raw_name, str) and raw_name and Path(raw_name).name == raw_name
                else ""
            )

            is_video = (
                bool(metadata.get("video_url"))
                or extension in _VIDEO_EXTENSIONS
                or metadata.get("type") == "video"
            )
            if is_video:
                videos.append(
                    InstagramMediaItem(
                        source_order=order,
                        filename=safe_name,
                        extension=extension or "mp4",
                        media_kind="video",
                    )
                )
                continue

            if not safe_name or extension not in _PHOTO_EXTENSIONS:
                continue

            photos.append(
                InstagramMediaItem(
                    source_order=order,
                    filename=safe_name,
                    extension=extension,
                    media_kind="photo",
                )
            )

        return InstagramMediaManifest(
            title=title,
            photos=tuple(sorted(photos, key=lambda item: item.source_order)),
            videos=tuple(sorted(videos, key=lambda item: item.source_order)),
        )

    def _gallery_base_command(
        self, proxy: Optional[str] = None, use_cookies: bool = True
    ) -> List[str]:
        """Build gallery-dl options shared by inspection and downloading."""
        cmd = [
            "gallery-dl",
            "--config-ignore",
            "--no-input",
            "--no-part",
            "--http-timeout", str(_SOCKET_TIMEOUT),
            # Do not let gallery-dl refresh the persistent cookies.txt volume.
            # The user intentionally manages that file outside the image.
            "-o", "extractor.cookies-update=false",
        ]
        if proxy:
            cmd.extend(["--proxy", proxy])
        if use_cookies:
            cmd.extend(self._gallery_cookie_args())
        cmd.extend(["--user-agent", self._resolve_user_agent(use_cookies=use_cookies)])
        return cmd

    async def _run_gallery_dl_with_proxy(
        self, build_cmd: Callable[[Optional[str]], List[str]]
    ) -> Tuple[bool, str, str]:
        """Run gallery-dl, retrying once via PROXY_URL on connectivity/geo blocks."""
        success, stdout, stderr = await self._run_gallery_dl(build_cmd(None))
        if (
            not success
            and self.settings.proxy_url
            and self._is_proxy_worthy(stderr)
        ):
            logger.info("gallery-dl blocked or unreachable — retrying via proxy")
            success, stdout, stderr = await self._run_gallery_dl(
                build_cmd(self.settings.proxy_url)
            )
        return success, stdout, stderr

    async def _run_gallery_dl(self, cmd: List[str]) -> Tuple[bool, str, str]:
        """Run gallery-dl under the normal download timeout."""
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=self.settings.download_timeout
            )
            return (
                process.returncode == 0,
                stdout.decode(errors="replace"),
                stderr.decode(errors="replace"),
            )
        except asyncio.TimeoutError:
            await self._terminate(process)
            return False, "", "gallery-dl timed out"
        except (OSError, asyncio.SubprocessError) as e:
            await self._terminate(process)
            return False, "", str(e)

    async def _inspect_twitter_media(
        self, url: str
    ) -> Optional[TwitterMediaManifest]:
        """Return X media ordering from gallery-dl, or None on safe fallback."""
        if not self._gallery_dl_available:
            logger.debug("gallery-dl is unavailable; using yt-dlp video path only")
            return None

        cmd = self._gallery_base_command()
        cmd.extend([
            "--dump-json",
            "--no-download",
            "-o", "extractor.twitter.videos=true",
            url,
        ])
        success, stdout, stderr = await self._run_gallery_dl(cmd)
        if not success:
            logger.warning(
                f"Could not inspect X media with gallery-dl: {stderr[:200]}"
            )
            return None

        manifest = self._parse_twitter_media_manifest(stdout)
        if not manifest.photos and not manifest.video_orders:
            logger.debug("gallery-dl found no X media items")
        return manifest

    async def _download_twitter_photos(
        self,
        url: str,
        output_dir: Path,
        manifest: TwitterMediaManifest,
    ) -> List[DownloadResult]:
        """Download only static X photos described by a media manifest."""
        if not manifest.photos:
            return []

        photo_dir = output_dir / "photos"
        photo_dir.mkdir(parents=True, exist_ok=True)

        cmd = self._gallery_base_command()
        cmd.extend([
            "--directory", str(photo_dir),
            "--filename", "{filename}.{extension}",
            "-o", "extractor.twitter.videos=false",
            url,
        ])
        success, _, stderr = await self._run_gallery_dl(cmd)
        if not success:
            logger.warning(f"Could not download X photos with gallery-dl: {stderr[:200]}")
            return []

        results: List[DownloadResult] = []
        for photo in manifest.photos:
            output_path = photo_dir / f"{photo.filename}.{photo.extension}"
            if not output_path.is_file():
                logger.warning(f"Expected X photo was not downloaded: {output_path.name}")
                continue
            results.append(
                DownloadResult(
                    success=True,
                    output_path=output_path,
                    file_size=output_path.stat().st_size,
                    title=manifest.title or photo.filename,
                    platform="twitter",
                    media_kind="photo",
                    source_order=photo.source_order,
                )
            )
        return results

    @staticmethod
    def _extract_gallery_dl_json_error(payload: str) -> str:
        """Return the error string from gallery-dl ``--dump-json`` output, if any.

        gallery-dl's ``DataJob`` catches extractor exceptions and still exits 0,
        recording ``[-1, {"error": ..., "message": ...}]`` in the JSON stream.
        """
        try:
            messages = json.loads(payload)
        except json.JSONDecodeError:
            return ""
        if not isinstance(messages, list):
            return ""
        for message in messages:
            if (
                isinstance(message, list)
                and len(message) >= 2
                and message[0] == -1
                and isinstance(message[1], dict)
            ):
                err = str(message[1].get("error") or "").strip()
                msg = str(message[1].get("message") or "").strip()
                if err and msg:
                    return f"{err}: {msg}"
                return msg or err or "gallery-dl extraction error"
        return ""

    @staticmethod
    def _parse_ytdlp_instagram_manifest(payload: str) -> InstagramMediaManifest:
        """Read ``yt-dlp --dump-single-json --ignore-no-formats-error`` output for Instagram.

        yt-dlp can fetch public Instagram posts and carousels without Instagram
        cookies. Video entries carry non-empty ``formats``; photo entries have
        empty ``formats`` and expose full-resolution image candidates under
        ``thumbnails`` (or ``thumbnail``).
        """
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            return InstagramMediaManifest(source="yt-dlp")

        if not isinstance(data, dict):
            return InstagramMediaManifest(source="yt-dlp")

        raw_entries = (
            data.get("entries")
            if data.get("_type") == "playlist" and isinstance(data.get("entries"), list)
            else [data]
        )

        title = ""
        for field_name in ("description", "title"):
            val = data.get(field_name)
            if isinstance(val, str) and val.strip():
                title = val.strip()
                break

        photos: list[InstagramMediaItem] = []
        videos: list[InstagramMediaItem] = []

        for order, entry in enumerate(raw_entries, 1):
            if not isinstance(entry, dict):
                continue

            if not title:
                for field_name in ("description", "title"):
                    val = entry.get(field_name)
                    if isinstance(val, str) and val.strip():
                        title = val.strip()
                        break

            raw_id = str(entry.get("id") or f"item_{order}")
            safe_id = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_id).strip("._") or f"item_{order}"

            formats = [
                f for f in (entry.get("formats") or [])
                if isinstance(f, dict) and f.get("url")
            ]
            if formats:
                videos.append(
                    InstagramMediaItem(
                        source_order=order,
                        filename=safe_id,
                        extension="mp4",
                        media_kind="video",
                    )
                )
                continue

            best_url = ""
            thumbnails = entry.get("thumbnails")
            if isinstance(thumbnails, list):
                valid_thumbs = [
                    t for t in thumbnails
                    if isinstance(t, dict)
                    and isinstance(t.get("url"), str)
                    and t["url"].startswith(("http://", "https://"))
                ]
                if valid_thumbs:
                    # Pick highest pixel area; when dimensions are missing,
                    # preserve yt-dlp's ascending order (last entry is largest).
                    best_thumb = max(
                        enumerate(valid_thumbs),
                        key=lambda pair: (
                            (pair[1].get("width") or 0) * (pair[1].get("height") or 0),
                            pair[0],
                        ),
                    )[1]
                    best_url = best_thumb["url"]

            if not best_url:
                thumb_url = entry.get("thumbnail")
                if isinstance(thumb_url, str) and thumb_url.startswith(("http://", "https://")):
                    best_url = thumb_url

            if not best_url:
                continue

            path_suffix = Path(urlparse(best_url).path).suffix.lower().lstrip(".")
            ext = path_suffix if path_suffix in _PHOTO_EXTENSIONS else "jpg"
            photos.append(
                InstagramMediaItem(
                    source_order=order,
                    filename=safe_id,
                    extension=ext,
                    media_kind="photo",
                    download_url=best_url,
                )
            )

        return InstagramMediaManifest(
            title=title,
            photos=tuple(photos),
            videos=tuple(videos),
            source="yt-dlp",
        )

    async def _inspect_instagram_media(
        self, url: str
    ) -> Optional[InstagramMediaManifest]:
        """Return Instagram media ordering from gallery-dl, or None on safe fallback."""
        if not self._gallery_dl_available or not self._is_instagram_single_post_url(url):
            return None

        def build_cmd(proxy: Optional[str]) -> List[str]:
            cmd = self._gallery_base_command(proxy=proxy)
            cmd.extend([
                "--dump-json",
                "--no-download",
                "-o", "extractor.instagram.videos=merged",
                "-o", "extractor.instagram.previews=false",
                "-o", "extractor.instagram.audio=false",
                url,
            ])
            return cmd

        success, stdout, stderr = await self._run_gallery_dl_with_proxy(build_cmd)
        if not success:
            logger.warning(
                f"Could not inspect Instagram media with gallery-dl: {stderr[:200]}"
            )
            return None

        json_error = self._extract_gallery_dl_json_error(stdout)
        if json_error:
            # DataJob reports extractor failures in stdout while still exiting 0.
            if self.settings.proxy_url and self._is_proxy_worthy(json_error):
                logger.info("gallery-dl Instagram inspect blocked — retrying via proxy")
                success, stdout, stderr = await self._run_gallery_dl(
                    build_cmd(self.settings.proxy_url)
                )
                json_error = (
                    self._extract_gallery_dl_json_error(stdout)
                    if success
                    else (stderr or "gallery-dl failed")
                )
            if json_error:
                logger.warning(
                    f"gallery-dl Instagram inspect returned error: {json_error[:200]}"
                )
                return None

        manifest = self._parse_instagram_media_manifest(stdout)
        if not manifest.photos and not manifest.videos:
            logger.warning("gallery-dl returned no Instagram media items")
            return None
        return manifest

    async def _inspect_instagram_media_via_ytdlp(
        self, url: str
    ) -> Optional[InstagramMediaManifest]:
        """Inspect a public Instagram post/carousel via yt-dlp without failing on photos."""
        if not self._is_instagram_single_post_url(url):
            return None

        async def run_probe(
            proxy: Optional[str] = None, use_cookies: bool = True
        ) -> Tuple[bool, str, str]:
            cmd = [
                "yt-dlp",
                "--dump-single-json",
                "--skip-download",
                "--ignore-no-formats-error",
                "--no-warnings",
                "--no-update",
                "--socket-timeout", str(_SOCKET_TIMEOUT),
            ]
            if proxy:
                cmd.extend(["--proxy", proxy])
            if use_cookies:
                cmd.extend(self._cookie_args())
            cmd.extend(["--user-agent", self._resolve_user_agent(use_cookies=use_cookies)])
            cmd.append(url)

            process = None
            try:
                process = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout, stderr = await asyncio.wait_for(
                    process.communicate(), timeout=self.settings.download_timeout
                )
                return (
                    process.returncode == 0,
                    stdout.decode(errors="replace"),
                    stderr.decode(errors="replace"),
                )
            except asyncio.TimeoutError:
                await self._terminate(process)
                return False, "", "yt-dlp Instagram probe timed out"
            except (OSError, asyncio.SubprocessError) as e:
                await self._terminate(process)
                return False, "", str(e)

        success, stdout, stderr = await run_probe(use_cookies=True)
        if not success and self._cookie_args():
            logger.info("yt-dlp Instagram probe failed with cookies — retrying without cookies")
            success, stdout, stderr = await run_probe(use_cookies=False)

        if not success and self.settings.proxy_url and self._is_proxy_worthy(stderr):
            logger.info("yt-dlp Instagram probe blocked — retrying via proxy")
            success, stdout, stderr = await run_probe(
                proxy=self.settings.proxy_url, use_cookies=True
            )
            if not success and self._cookie_args():
                success, stdout, stderr = await run_probe(
                    proxy=self.settings.proxy_url, use_cookies=False
                )

        if not success:
            logger.warning(f"Could not inspect Instagram media with yt-dlp: {stderr[:200]}")
            return None

        manifest = self._parse_ytdlp_instagram_manifest(stdout)
        if not manifest.photos and not manifest.videos:
            return None
        return manifest

    async def _download_direct_photos(
        self,
        output_dir: Path,
        manifest: InstagramMediaManifest,
    ) -> List[DownloadResult]:
        """Download Instagram photos directly from CDN URLs extracted by yt-dlp."""
        if not manifest.photos:
            return []

        photo_dir = output_dir / "photos"
        photo_dir.mkdir(parents=True, exist_ok=True)

        headers = {
            "User-Agent": self._resolve_user_agent(use_cookies=False),
            "Referer": "https://www.instagram.com/",
        }
        content_type_exts = {
            "image/jpeg": "jpg",
            "image/jpg": "jpg",
            "image/png": "png",
            "image/webp": "webp",
        }
        http_proxy = (
            self.settings.proxy_url
            if self.settings.proxy_url
            and self.settings.proxy_url.startswith(("http://", "https://"))
            else None
        )
        timeout = aiohttp.ClientTimeout(total=self.settings.download_timeout, sock_read=_SOCKET_TIMEOUT)

        results: List[DownloadResult] = []
        async with aiohttp.ClientSession(headers=headers, timeout=timeout) as session:
            for photo in manifest.photos:
                if not photo.download_url:
                    continue
                data: Optional[bytes] = None
                ext = photo.extension if photo.extension in _PHOTO_EXTENSIONS else "jpg"

                for proxy in (None, http_proxy) if http_proxy else (None,):
                    try:
                        async with session.get(photo.download_url, proxy=proxy) as resp:
                            if resp.status != 200:
                                logger.warning(
                                    f"Direct Instagram photo download returned HTTP {resp.status}"
                                )
                                continue
                            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                            if ctype in content_type_exts:
                                ext = content_type_exts[ctype]
                            data = await resp.read()
                            break
                    except Exception as e:
                        logger.warning(f"Direct Instagram photo download error: {e}")

                if not data:
                    continue

                output_path = photo_dir / f"{photo.filename}.{ext}"
                output_path.write_bytes(data)
                results.append(
                    DownloadResult(
                        success=True,
                        output_path=output_path,
                        file_size=len(data),
                        title=manifest.title or photo.filename,
                        platform="instagram",
                        media_kind="photo",
                        source_order=photo.source_order,
                    )
                )

        return sorted(results, key=lambda item: item.source_order or 1_000_000)

    async def _download_instagram_photos(
        self,
        url: str,
        output_dir: Path,
        manifest: InstagramMediaManifest,
    ) -> List[DownloadResult]:
        """Download only static Instagram photos described by a media manifest."""
        if not manifest.photos:
            return []

        photo_dir = output_dir / "photos"
        photo_dir.mkdir(parents=True, exist_ok=True)

        def build_cmd(proxy: Optional[str]) -> List[str]:
            cmd = self._gallery_base_command(proxy=proxy)
            cmd.extend([
                "--directory", str(photo_dir),
                "--filename", "{filename}.{extension}",
                "-o", "extractor.instagram.videos=false",
                "-o", "extractor.instagram.previews=false",
                "-o", "extractor.instagram.audio=false",
                url,
            ])
            return cmd

        success, _, stderr = await self._run_gallery_dl_with_proxy(build_cmd)
        if not success:
            logger.warning(
                f"Could not download Instagram photos with gallery-dl: {stderr[:200]}"
            )
            return []

        results: List[DownloadResult] = []
        for photo in manifest.photos:
            output_path = photo_dir / f"{photo.filename}.{photo.extension}"
            if not output_path.is_file():
                logger.warning(
                    f"Expected Instagram photo was not downloaded: {output_path.name}"
                )
                continue
            results.append(
                DownloadResult(
                    success=True,
                    output_path=output_path,
                    file_size=output_path.stat().st_size,
                    title=manifest.title or photo.filename,
                    platform="instagram",
                    media_kind="photo",
                    source_order=photo.source_order,
                )
            )
        return results

    async def _download_instagram_videos(
        self,
        url: str,
        output_dir: Path,
        manifest: InstagramMediaManifest,
    ) -> List[DownloadResult]:
        """Fallback: download Instagram videos directly via gallery-dl when yt-dlp fails.

        Covers cases like ``/share/reel/...`` links or carousels where yt-dlp
        fails to extract video formats even though gallery-dl resolved them.
        """
        if not manifest.videos:
            return []

        video_dir = output_dir / "videos"
        video_dir.mkdir(parents=True, exist_ok=True)

        def build_cmd(proxy: Optional[str]) -> List[str]:
            cmd = self._gallery_base_command(proxy=proxy)
            cmd.extend([
                "--directory", str(video_dir),
                "--filename", "{filename}.{extension}",
                "--filter", "video_url",
                "-o", "extractor.instagram.videos=merged",
                "-o", "extractor.instagram.previews=false",
                "-o", "extractor.instagram.audio=false",
                url,
            ])
            return cmd

        success, _, stderr = await self._run_gallery_dl_with_proxy(build_cmd)
        if not success:
            logger.warning(
                f"Could not download Instagram videos with gallery-dl: {stderr[:200]}"
            )
            return []

        results: List[DownloadResult] = []
        matched_paths: set[Path] = set()
        unmatched_videos: list[InstagramMediaItem] = []

        for video in manifest.videos:
            if video.filename and video.extension:
                output_path = video_dir / f"{video.filename}.{video.extension}"
                if output_path.is_file():
                    matched_paths.add(output_path)
                    results.append(
                        DownloadResult(
                            success=True,
                            output_path=output_path,
                            file_size=output_path.stat().st_size,
                            title=manifest.title or video.filename,
                            platform="instagram",
                            media_kind="video",
                            source_order=video.source_order,
                        )
                    )
                    continue
            unmatched_videos.append(video)

        if unmatched_videos:
            leftover_files = [
                f for f in self._find_downloaded_files(video_dir)
                if f not in matched_paths
            ]
            for video, output_path in zip(unmatched_videos, leftover_files):
                results.append(
                    DownloadResult(
                        success=True,
                        output_path=output_path,
                        file_size=output_path.stat().st_size,
                        title=manifest.title or output_path.stem,
                        platform="instagram",
                        media_kind="video",
                        source_order=video.source_order,
                    )
                )

        return sorted(results, key=lambda item: item.source_order or 1_000_000)

    async def get_info(self, url: str) -> Optional[dict]:
        """
        Get video info without downloading.

        Returns:
            Dict with video metadata or None on failure.
        """
        cmd = [
            "yt-dlp",
            "--dump-json",
            "--no-download",
            "--no-playlist",
        ]

        cmd.extend(self._cookie_args())
        cmd.extend(["--user-agent", self._resolve_user_agent(use_cookies=True)])

        cmd.append(url)

        result = None
        try:
            result = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(
                result.communicate(), timeout=self.settings.download_timeout
            )

            if result.returncode != 0:
                logger.debug(f"get_info failed: {stderr.decode()[:200]}")
                return None

            return json.loads(stdout.decode())

        except asyncio.TimeoutError:
            await self._terminate(result)
            logger.debug("get_info timed out")
            return None
        except (asyncio.SubprocessError, json.JSONDecodeError) as e:
            logger.debug(f"get_info error: {e}")
            return None

    async def get_formats(self, url: str) -> List[dict]:
        """
        Get available formats for a URL.

        Returns:
            List of format dicts with id, ext, resolution, etc.
        """
        info = await self.get_info(url)
        if not info:
            return []

        formats = info.get("formats", [])
        result = []

        for f in formats:
            format_id = f.get("format_id", "")
            ext = f.get("ext", "")
            format_note = f.get("format_note", "")
            resolution = f.get("resolution", "")

            # Determine type
            if f.get("vcodec") == "none" or not f.get("vcodec"):
                media_type = "audio"
            elif f.get("acodec") == "none" or not f.get("acodec"):
                media_type = "video"
            else:
                media_type = "video+audio"

            result.append({
                "format_id": format_id,
                "ext": ext,
                "type": media_type,
                "resolution": resolution or format_note,
                "filesize": f.get("filesize") or f.get("filesize_approx", 0),
            })

        return result

    async def download(
        self,
        url: str,
        output_dir: Path,
        preferred_format: MediaFormat = MediaFormat.AUTO,
        progress_callback: Optional[callable] = None,
        max_height: Optional[int] = None,
    ) -> DownloadResult:
        """
        Download media from URL.

        Args:
            url: Media URL
            output_dir: Directory to save downloaded file
            preferred_format: Preferred media format (video/audio/auto)
            progress_callback: Optional callback for progress updates
            max_height: Optional max video height (e.g. 720) from the picker

        Returns:
            DownloadResult with success status and file info.
        """
        results = await self.download_many(
            url=url,
            output_dir=output_dir,
            preferred_format=preferred_format,
            progress_callback=progress_callback,
            max_height=max_height,
        )
        if results:
            # Keep the original single-result API for callers outside the bot.
            return results[0]
        return DownloadResult(success=False, error="Download failed.")

    async def download_many(
        self,
        url: str,
        output_dir: Path,
        preferred_format: MediaFormat = MediaFormat.AUTO,
        progress_callback: Optional[callable] = None,
        max_height: Optional[int] = None,
    ) -> List[DownloadResult]:
        """Download a URL and return every media item produced by yt-dlp.

        Most supported URLs produce one file. X posts can contain multiple
        videos, however, and yt-dlp exposes those as multiple playlist entries.
        The bot needs the complete list so it can upload every entry instead of
        selecting the largest file.

        ``download`` remains the compatibility wrapper for callers that expect
        a single ``DownloadResult``; new callers should use this method when a
        source may contain multiple media items.
        """
        if not self.validate_url(url):
            return [DownloadResult(success=False, error="Invalid URL")]

        platform = self.detect_platform(url)
        effective_format = self._effective_format(platform, preferred_format)
        logger.info(f"Starting download", platform=platform, url=url[:80])
        existing_files = set(self._find_downloaded_files(output_dir))

        manifest: Optional[TwitterMediaManifest | InstagramMediaManifest] = None
        photo_results: List[DownloadResult] = []
        if platform == "twitter" and self._gallery_dl_available:
            manifest = await self._inspect_twitter_media(url)
            if manifest and manifest.photos:
                photo_results = await self._download_twitter_photos(
                    url, output_dir, manifest
                )
                # yt-dlp deliberately reports a photo-only X post as having no
                # video. Avoid that expected failure path when gallery-dl has
                # already supplied the post's complete static media.
                if not manifest.video_orders:
                    if photo_results:
                        return photo_results
                    return [
                        DownloadResult(
                            success=False,
                            error="Could not download images from this X post",
                            platform=platform,
                        )
                    ]
        elif platform == "instagram" and self._is_instagram_single_post_url(url):
            if self._gallery_dl_available:
                manifest = await self._inspect_instagram_media(url)
            if manifest is None:
                manifest = await self._inspect_instagram_media_via_ytdlp(url)
            if manifest and manifest.photos:
                if getattr(manifest, "source", "gallery-dl") == "yt-dlp":
                    photo_results = await self._download_direct_photos(
                        output_dir, manifest
                    )
                else:
                    photo_results = await self._download_instagram_photos(
                        url, output_dir, manifest
                    )
                # yt-dlp raises "There is no video in this post" on photo-only
                # Instagram posts/carousels. Return the photos directly when no
                # videos are present in the manifest.
                if not manifest.video_orders:
                    if photo_results:
                        return photo_results
                    return [
                        DownloadResult(
                            success=False,
                            error="Could not download images from this Instagram post",
                            platform=platform,
                        )
                    ]

        # For mixed Instagram carousels (photos + videos), yt-dlp includes
        # photo slides in its playlist with empty formats and errors out on
        # them. Restrict yt-dlp to the known 1-based video indices so it
        # downloads only the video slides cleanly.
        playlist_items: Optional[Tuple[int, ...]] = (
            manifest.video_orders
            if (
                platform == "instagram"
                and manifest
                and manifest.photos
                and manifest.video_orders
            )
            else None
        )

        # Build and run.
        cmd = self._build_command(
            url,
            output_dir,
            effective_format,
            max_height=max_height,
            playlist_items=playlist_items,
        )
        result = await self._run_download(cmd, output_dir, platform, progress_callback)

        # Fallback: cookies can break extraction on some sites (e.g. a flagged
        # YouTube session forces a format-less "tv downgraded" response). If a
        # format/extraction error came back and cookies were in play, retry
        # once without them. Always adopt the retry's result (even on
        # failure) so the connectivity/proxy fallback stages below see the
        # retry's actual error rather than the stale original — otherwise a
        # real connectivity failure surfaced by the retry gets masked by the
        # original "format not available" message and never reaches them.
        if (
            not result.success
            and self._cookie_args()
            and self._is_format_error(result.error)
        ):
            logger.info(
                "Format error with cookies — retrying without cookies", platform=platform
            )
            cmd = self._build_command(
                url,
                output_dir,
                effective_format,
                max_height=max_height,
                use_cookies=False,
                playlist_items=playlist_items,
            )
            result = await self._run_download(cmd, output_dir, platform, progress_callback)

        # Transient connectivity failures (a handshake stall, a reset, a
        # momentary drop) often clear up on their own — a site can resolve to
        # a pool of several IPs where only some are actually reachable, and
        # each fresh attempt re-resolves DNS and gets an independent shot at
        # a working one. Worth a few bare retries on the same path before
        # reaching for a proxy.
        attempt = 0
        while (
            not result.success
            and self._is_connectivity_error(result.error)
            and attempt < _CONNECTIVITY_RETRY_ATTEMPTS
        ):
            attempt += 1
            logger.info(
                f"Transient connectivity error — retrying ({attempt}/{_CONNECTIVITY_RETRY_ATTEMPTS})",
                platform=platform,
            )
            result = await self._run_download(cmd, output_dir, platform, progress_callback)

        if (
            not result.success
            and self.settings.proxy_url
            and self._is_proxy_worthy(result.error)
        ):
            logger.info(
                "Geo-restriction or connectivity block detected — retrying via proxy",
                platform=platform,
            )
            cmd = self._build_command(
                url,
                output_dir,
                effective_format,
                proxy=self.settings.proxy_url,
                max_height=max_height,
                playlist_items=playlist_items,
            )
            result = await self._run_download(cmd, output_dir, platform, progress_callback)

            # Cookies captured on the normal network path often get flagged
            # by the site when replayed from the proxy's very different exit
            # IP, producing the same degraded "format not available"
            # response the non-proxied cookie fallback above handles — so
            # apply the same drop-cookies retry here too.
            if (
                not result.success
                and self._cookie_args()
                and self._is_format_error(result.error)
            ):
                logger.info(
                    "Format error via proxy with cookies — retrying via proxy without cookies",
                    platform=platform,
                )
                cmd = self._build_command(
                    url,
                    output_dir,
                    effective_format,
                    proxy=self.settings.proxy_url,
                    max_height=max_height,
                    use_cookies=False,
                    playlist_items=playlist_items,
                )
                result = await self._run_download(cmd, output_dir, platform, progress_callback)

        if not result.success:
            if (
                platform == "instagram"
                and manifest
                and getattr(manifest, "videos", ())
                and getattr(manifest, "source", "gallery-dl") == "gallery-dl"
                and effective_format != MediaFormat.AUDIO
            ):
                logger.info(
                    "yt-dlp failed on Instagram video(s) — falling back to gallery-dl",
                    platform=platform,
                )
                fallback_videos = await self._download_instagram_videos(
                    url, output_dir, manifest
                )
                if fallback_videos:
                    all_results = [*photo_results, *fallback_videos]
                    return sorted(
                        all_results,
                        key=lambda media: media.source_order or 1_000_000,
                    )
            if photo_results:
                return sorted(
                    photo_results,
                    key=lambda photo: photo.source_order or 1_000_000,
                )
            return [result]

        video_results = self._collect_download_results(
            result=result,
            output_dir=output_dir,
            platform=platform,
            existing_files=existing_files,
        )
        if not manifest:
            return video_results

        for video_result, source_order in zip(video_results, manifest.video_orders):
            video_result.source_order = source_order

        all_results = [*photo_results, *video_results]
        return sorted(
            all_results,
            key=lambda media: media.source_order or 1_000_000,
        )

    # Substrings in yt-dlp stderr that indicate a country/region licensing block.
    _GEO_MARKERS = (
        "geo restriction",
        "geo-restricted",
        "not available from your location",
        "not available in your country",
        "available in your country",
        "in your region",
        "blocked it in your country",
    )

    # Substrings indicating the connection itself was blocked/dropped (ISP
    # filtering, anti-bot IP blocks, etc.) rather than a normal transient
    # network hiccup — worth one retry through the proxy, same as a geo-block.
    _CONNECTIVITY_MARKERS = (
        "handshake operation timed out",
        "connection refused",
        "network is unreachable",
        "unable to download webpage",
        "unable to connect to proxy",
        "connection reset by peer",
        # DNS resolution failures. Common when an ISP/DPI blocks the
        # dynamically-generated per-session CDN hostname yt-dlp is handed
        # (e.g. "rr3---sn-xxxx.googlevideo.com") while the main site domain
        # stays reachable — extraction succeeds but the byte-fetch can't
        # resolve. A proxy retry re-resolves through the proxy instead.
        "name or service not known",
        "temporary failure in name resolution",
        "nodename nor servname provided",
    )

    # Substrings indicating the host IP was flagged by a site's anti-bot wall
    # (e.g. YouTube on datacenter IPs). Bare retries on the same IP won't help,
    # so only the proxy fallback should trigger.
    _BOT_BLOCK_MARKERS = (
        "confirm you're not a bot",
    )

    def _is_geo_blocked(self, error: str) -> bool:
        """True if the failure looks like a country/region licensing block."""
        e = (error or "").lower()
        return any(m in e for m in self._GEO_MARKERS)

    def _is_bot_blocked(self, error: str) -> bool:
        """True if the failure is an anti-bot IP challenge."""
        e = (error or "").replace("\u2019", "'").lower()
        return any(m in e for m in self._BOT_BLOCK_MARKERS)

    def _is_connectivity_error(self, error: str) -> bool:
        """True if the failure looks like a transient connection/handshake
        problem (as opposed to a definitive geo/content block) — worth a bare
        retry on the same path before trying a proxy."""
        e = (error or "").lower()
        return any(m in e for m in self._CONNECTIVITY_MARKERS)

    def _is_proxy_worthy(self, error: str) -> bool:
        """True if a proxied retry is likely to help: an explicit geo-block,
        an anti-bot IP challenge, or the connection itself being blocked/dropped."""
        return (
            self._is_geo_blocked(error)
            or self._is_bot_blocked(error)
            or self._is_connectivity_error(error)
        )

    @staticmethod
    def _is_format_error(error: str) -> bool:
        """True if the failure is a format/extraction problem cookies might cause."""
        e = (error or "").lower()
        return (
            "requested format is not available" in e
            or "unable to extract" in e
            or "no video formats" in e
        )

    @staticmethod
    async def _terminate(process) -> None:
        """Kill a still-running subprocess and reap it (best effort)."""
        if process and process.returncode is None:
            try:
                process.kill()
                await process.wait()
            except ProcessLookupError:
                pass

    async def _stream(self, process, progress_callback: Optional[Callable]) -> str:
        """Read the subprocess to completion, forwarding throttled progress.

        Returns the collected stderr text. stdout PROG lines drive
        ``progress_callback`` (at most once per ``_PROGRESS_MIN_INTERVAL``,
        always firing on 100%); other stdout lines are discarded.
        """
        stderr_chunks: List[str] = []
        emit_lock = asyncio.Lock()
        last_emit = 0.0

        async def emit(info: dict, force: bool = False) -> None:
            nonlocal last_emit
            if not progress_callback:
                return
            if not force and time.monotonic() - last_emit < _PROGRESS_MIN_INTERVAL:
                return
            async with emit_lock:
                last_emit = time.monotonic()
                try:
                    await progress_callback(info)
                except Exception as e:  # a failed edit must not break the download
                    logger.debug(f"progress callback error: {e}")

        announced_processing = False

        async def drain_stderr():
            nonlocal announced_processing
            while True:
                line = await process.stderr.readline()
                if not line:
                    break
                text = line.decode(errors="replace")
                stderr_chunks.append(text)
                # Surface the post-download processing phase once, so the bar
                # doesn't sit at a confusing 100% during the merge/recode.
                if not announced_processing and any(m in text for m in _POSTPROCESS_MARKERS):
                    announced_processing = True
                    await emit({"stage": "process"}, force=True)

        stderr_task = asyncio.ensure_future(drain_stderr())
        try:
            while True:
                raw = await process.stdout.readline()
                if not raw:
                    break
                info = parse_progress_line(raw.decode(errors="replace").strip())
                if info is None:
                    continue
                info["stage"] = "download"
                done = info["percent"] is not None and info["percent"] >= 100
                await emit(info, force=done)
        except asyncio.CancelledError:
            # Timeout/cancel: don't await the process here (it isn't dead yet —
            # the caller kills it). Just stop draining stderr and propagate.
            stderr_task.cancel()
            raise

        # Normal completion: stdout closed, so the process is finishing.
        await process.wait()
        await stderr_task
        return "".join(stderr_chunks)

    async def _run_download(
        self,
        cmd: List[str],
        output_dir: Path,
        platform: str,
        progress_callback: Optional[Callable] = None,
    ) -> DownloadResult:
        """Run a single yt-dlp invocation and parse the result.

        Streams download progress to ``progress_callback``. Bounded by
        ``DOWNLOAD_TIMEOUT``; on timeout or cancellation the child process is
        killed so it can't keep downloading in the background.
        """
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )

            try:
                stderr = await asyncio.wait_for(
                    self._stream(process, progress_callback),
                    timeout=self.settings.download_timeout,
                )
            except asyncio.TimeoutError:
                await self._terminate(process)
                logger.error(
                    f"Download timed out after {self.settings.download_timeout}s"
                )
                return DownloadResult(
                    success=False,
                    error=f"Download timed out after {self.settings.download_timeout}s",
                    platform=platform,
                )

            if process.returncode != 0:
                error_msg = stderr.strip()
                # Try to extract useful error message
                if "ERROR" in error_msg:
                    error_lines = [l for l in error_msg.split("\n") if "ERROR" in l]
                    if error_lines:
                        error_msg = error_lines[-1]
                else:
                    error_msg = error_msg[:200] if error_msg else "Unknown error"

                logger.error(f"Download failed: {error_msg}")
                return DownloadResult(success=False, error=error_msg, platform=platform)

            # Find downloaded file. Keep this legacy single-result path for
            # direct callers of _run_download; download_many collects all
            # media files after the process exits.
            output_file = self._find_downloaded_file(output_dir)
            if not output_file:
                return DownloadResult(
                    success=False,
                    error="Download completed but output file not found",
                    platform=platform,
                )

            return self._result_for_file(
                output_file, output_dir, platform, use_directory_metadata=True
            )

        except asyncio.CancelledError:
            # User cancelled (/cancel) — stop the child process, then propagate.
            await self._terminate(process)
            raise
        except Exception as e:
            logger.error(f"Download exception: {e}")
            await self._terminate(process)
            return DownloadResult(
                success=False,
                error=str(e)[:200],
                platform=platform,
            )

    def _effective_format(self, platform: str, preferred: MediaFormat) -> MediaFormat:
        """Resolve the format to actually download.

        Audio-only platforms (e.g. SoundCloud) are always fetched as audio so
        the result is a tagged MP3 with cover art, regardless of the user's
        video/auto preference.
        """
        if platform in self.AUDIO_ONLY_PLATFORMS:
            return MediaFormat.AUDIO
        return preferred

    @staticmethod
    def _video_selector(max_height: Optional[int]) -> str:
        """yt-dlp -f selector for video, optionally capped to a max height."""
        if max_height:
            h = f"[height<=?{max_height}]"
            return (
                f"bestvideo{h}[ext=mp4]+bestaudio[ext=m4a]/"
                f"bestvideo{h}+bestaudio/best{h}/best"
            )
        return "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo[ext=webm]+bestaudio[ext=webm]/18/best"

    def _build_command(
        self,
        url: str,
        output_dir: Path,
        preferred_format: MediaFormat,
        proxy: Optional[str] = None,
        max_height: Optional[int] = None,
        use_cookies: bool = True,
        playlist_items: Optional[Sequence[int]] = None,
    ) -> List[str]:
        """Build yt-dlp command with appropriate options."""
        # --restrict-filenames: ASCII-only, no spaces/special chars in the
        # %(title)s-derived output filename. Some titles contain characters
        # (e.g. a literal "%") that make ffmpeg's own file writer choke with
        # "Error opening output files: Invalid argument" during the
        # --recode-video/--movflags postprocessing step.
        platform = self.detect_platform(url)
        allow_multi_entry = platform == "twitter" or (
            platform == "instagram" and self._is_instagram_single_post_url(url)
        )
        cmd = ["yt-dlp", "--restrict-filenames"]
        # X posts and Instagram carousels represent multi-video posts as a
        # playlist. Keep the historical single-entry behavior for every other
        # site (and for Instagram profile/tag URLs), but let single posts
        # return all video entries so the caller can upload the complete post.
        if not allow_multi_entry:
            cmd.append("--no-playlist")
        elif playlist_items:
            cmd.extend([
                "--playlist-items",
                ",".join(str(item) for item in playlist_items),
            ])

        # Route through a proxy (used only for the geo-restriction fallback retry)
        if proxy:
            cmd.extend(["--proxy", proxy])

        # Cookie authentication (skipped on the no-cookies fallback retry)
        if use_cookies:
            cmd.extend(self._cookie_args())

        # Suppress version update warning
        cmd.append("--no-update")
        cmd.extend(["--user-agent", self._resolve_user_agent(use_cookies)])

        # Output template
        if allow_multi_entry:
            # Include both the entry index and media id. A title-only template
            # can collide when several videos share the same post title.
            output_template = str(
                output_dir / "%(playlist_index)s-%(title)s [%(id)s].%(ext)s"
            )
        else:
            output_template = str(output_dir / "%(title)s.%(ext)s")
        cmd.extend(["-o", output_template])

        # Format selection based on preference
        if preferred_format == MediaFormat.AUDIO:
            cmd.extend([
                "-x",
                "--audio-format", "mp3",
                "--audio-quality", "0",
                # Bake cover art + tags into the mp3 itself
                "--embed-thumbnail",
                "--embed-metadata",
                # Sidecar metadata so we can read title/artist/duration without
                # a second network call (used to set the Telegram audio fields)
                "--write-info-json",
            ])
        else:
            # VIDEO and AUTO behave identically: best video+audio, merged to mp4,
            # with a fallback to format 18. Direct-file URLs (e.g. .webm on
            # imageboards) bypass the format selector — yt-dlp downloads the raw
            # file — so re-encode anything non-mp4 to H.264/AAC and put the moov
            # atom up front, letting Telegram play it inline rather than as a
            # downloadable file.
            cmd.extend([
                "-f", self._video_selector(max_height),
                "--merge-output-format", "mp4",
                "--recode-video", "mp4",
                # Scoped to the video-recode postprocessor specifically — a
                # bare "ffmpeg:" key applies to *every* ffmpeg postprocessor
                # yt-dlp runs, including the unrelated thumbnail-to-jpg
                # conversion below, where an mp4-only muxer flag like
                # -movflags has no business being and can make it choke.
                "--postprocessor-args", "VideoConvertor:-movflags +faststart",
            ])

        if allow_multi_entry and "--write-info-json" not in cmd:
            # Per-entry sidecars let the uploader retain the individual title
            # and duration when a post contains several videos.
            cmd.append("--write-info-json")

        # Write the raw thumbnail as-is. Deliberately NOT using
        # --convert-thumbnails: yt-dlp's own converter unconditionally forces
        # ffmpeg's "-f image2" demuxer on the input, which can't parse AVIF
        # thumbnails (an ISOBMFF/AV1 container, not a raw image2 bitstream)
        # and fails with "Error opening output files: Invalid argument".
        # _prepare_thumbnail() in uploader.py does its own plain, format-
        # agnostic ffmpeg conversion downstream instead.
        cmd.append("--write-thumbnail")

        # Per-connection network stall timeout
        cmd.extend([
            "--socket-timeout", str(_SOCKET_TIMEOUT),
        ])

        # Don't overwrite
        cmd.append("--no-overwrites")

        # Emit machine-parseable download progress, one update per line, so the
        # runner can stream it back as a live bar.
        cmd.extend([
            "--no-warnings",
            "--progress",
            "--newline",
            "--progress-template", _PROGRESS_TEMPLATE,
        ])

        # URL
        cmd.append(url)

        return cmd

    def _find_downloaded_file(self, directory: Path) -> Optional[Path]:
        """Find the main downloaded media file in directory."""
        files = self._find_downloaded_files(directory)
        return max(files, key=lambda f: f.stat().st_size) if files else None

    def _find_downloaded_files(self, directory: Path) -> List[Path]:
        """Find all completed media files in a task directory.

        The filename sort is deterministic and preserves the playlist index
        for X multi-video output (the command template prefixes it). The
        single-file helper above intentionally keeps its old largest-file
        semantics for compatibility with external callers.
        """
        if not directory.exists():
            return []

        media_extensions = {
            ".mp4", ".mkv", ".webm", ".mp3", ".m4a", ".wav", ".flac", ".ogg"
        }
        return sorted(
            (
                f for f in directory.iterdir()
                if f.is_file() and f.suffix.lower() in media_extensions
            ),
            key=lambda f: f.name,
        )

    def _collect_download_results(
        self,
        result: DownloadResult,
        output_dir: Path,
        platform: str,
        existing_files: set[Path],
    ) -> List[DownloadResult]:
        """Turn all files created by one yt-dlp run into result objects."""
        files = [
            f for f in self._find_downloaded_files(output_dir)
            if f not in existing_files
        ]
        if not files and result.output_path:
            # A pre-existing file may be reused because --no-overwrites is set,
            # and mocked/legacy callers may return a path without creating it.
            files = [result.output_path]
        if not files:
            return [
                DownloadResult(
                    success=False,
                    error="Download completed but output file not found",
                    platform=platform,
                )
            ]

        use_directory_metadata = len(files) == 1
        return [
            self._result_for_file(
                output_file=file,
                output_dir=output_dir,
                platform=platform,
                use_directory_metadata=use_directory_metadata,
            )
            for file in files
        ]

    def _result_for_file(
        self,
        output_file: Path,
        output_dir: Path,
        platform: str,
        use_directory_metadata: bool = False,
    ) -> DownloadResult:
        """Build metadata for one completed media file."""
        file_size = output_file.stat().st_size if output_file.exists() else 0
        meta = self._read_info_json_for_file(output_file)
        if not meta and use_directory_metadata:
            meta = self._read_info_json(output_dir)
        title = meta.get("track") or meta.get("title") or output_file.stem
        performer = meta.get("artist") or meta.get("uploader") or ""
        try:
            duration = float(meta.get("duration") or 0.0)
        except (TypeError, ValueError):
            duration = 0.0

        thumbnail = self._find_thumbnail_for_file(output_file)
        if thumbnail is None and use_directory_metadata:
            thumbnail = self._find_thumbnail(output_dir)

        return DownloadResult(
            success=True,
            output_path=output_file,
            file_size=file_size,
            title=title,
            performer=performer,
            duration=duration,
            thumbnail_path=thumbnail,
            platform=platform,
        )

    def _find_thumbnail(self, directory: Path) -> Optional[Path]:
        """Find the downloaded cover-art image, if any."""
        if not directory.exists():
            return None

        thumb_extensions = (".jpg", ".jpeg", ".png", ".webp", ".avif")
        thumbs = [
            f for f in directory.iterdir()
            if f.is_file() and f.suffix.lower() in thumb_extensions
        ]
        if not thumbs:
            return None

        # Prefer jpg when there's a choice; _prepare_thumbnail() converts
        # whatever we hand it (raw source format, since we don't ask yt-dlp
        # to convert — see _build_command).
        thumbs.sort(key=lambda f: (f.suffix.lower() != ".jpg", f.name))
        return thumbs[0]

    def _find_thumbnail_for_file(self, output_file: Path) -> Optional[Path]:
        """Find a thumbnail whose basename matches one media file."""
        for suffix in (".jpg", ".jpeg", ".png", ".webp", ".avif"):
            candidate = output_file.with_suffix(suffix)
            if candidate.exists():
                return candidate
        return None

    def _read_info_json_for_file(self, output_file: Path) -> dict:
        """Read the sidecar metadata belonging to one media file."""
        sidecar = output_file.with_suffix(".info.json")
        if not sidecar.exists():
            return {}
        try:
            return json.loads(sidecar.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            logger.debug(f"Could not read info json {sidecar}: {e}")
            return {}

    def _read_info_json(self, directory: Path) -> dict:
        """Read the yt-dlp .info.json sidecar, if present."""
        if not directory.exists():
            return {}

        for f in directory.iterdir():
            if f.is_file() and f.name.endswith(".info.json"):
                try:
                    return json.loads(f.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as e:
                    logger.debug(f"Could not read info json: {e}")
                    return {}
        return {}

    def format_formats_list(self, formats: List[dict]) -> str:
        """Format formats list for display."""
        if not formats:
            return "No formats available."

        lines = ["Available formats:\n"]

        for i, fmt in enumerate(formats[:20], 1):  # Limit to 20
            fmt_id = fmt.get("format_id", "")
            ext = fmt.get("ext", "")
            fmt_type = fmt.get("type", "")
            res = fmt.get("resolution", "")
            size = fmt.get("filesize", 0)

            size_str = ""
            if size:
                size_str = f" ({size / (1024*1024):.1f}MB)"

            lines.append(f"  {i}. [{fmt_id}] {fmt_type} {ext} {res}{size_str}")

        if len(formats) > 20:
            lines.append(f"\n  ... and {len(formats) - 20} more formats")

        return "\n".join(lines)


# Convenience function
async def download_media(
    url: str,
    output_dir: Path,
    preferred_format: MediaFormat = MediaFormat.AUTO,
) -> DownloadResult:
    """Download media using default downloader."""
    downloader = YtDlpDownloader()
    return await downloader.download(url, output_dir, preferred_format)
