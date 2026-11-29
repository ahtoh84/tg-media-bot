"""Internationalization (English / Simplified Chinese) strings and Telegram menu helpers."""

from typing import Optional

from aiogram.types import BotCommand

SUPPORTED_LANGUAGES = ("en", "zh")
DEFAULT_LANGUAGE = "en"

_LANG_ALIASES = {
    "en": "en",
    "en-us": "en",
    "en_us": "en",
    "en-gb": "en",
    "english": "en",
    "英文": "en",
    "英语": "en",
    "zh": "zh",
    "zh-cn": "zh",
    "zh_cn": "zh",
    "zh-hans": "zh",
    "zh-tw": "zh",
    "cn": "zh",
    "chinese": "zh",
    "中文": "zh",
    "汉语": "zh",
    "简体中文": "zh",
}


def normalize_language(raw: Optional[str]) -> Optional[str]:
    """Normalize a user-supplied language token to ``'en'`` or ``'zh'`` (or None)."""
    if not raw or not isinstance(raw, str):
        return None
    return _LANG_ALIASES.get(raw.strip().lower())


def resolve_language(lang: Optional[str]) -> str:
    """Return a valid language code, falling back to English."""
    return normalize_language(lang) or DEFAULT_LANGUAGE


_BOT_COMMANDS: dict[str, list[tuple[str, str]]] = {
    "en": [
        ("start", "Start the bot"),
        ("help", "Show help and supported platforms"),
        ("audio", "Audio-only mode (MP3)"),
        ("video", "Video mode (default)"),
        ("formats", "Pick download quality for a URL"),
        ("status", "Show your active downloads"),
        ("cancel", "Cancel a download by task ID"),
        ("minimal", "Toggle minimal UI: on|off"),
        ("topic", "Restrict bot to one forum topic: lock|unlock|status"),
        ("lang", "Switch language (English / 中文)"),
    ],
    "zh": [
        ("start", "启动机器人"),
        ("help", "查看帮助和支持的平台"),
        ("audio", "切换为仅音频模式 (MP3)"),
        ("video", "切换为视频模式（默认）"),
        ("formats", "为链接选择下载画质"),
        ("status", "查看当前下载任务"),
        ("cancel", "按任务 ID 取消下载"),
        ("minimal", "开关极简模式：on|off"),
        ("topic", "限制仅在当前话题响应：lock|unlock|status"),
        ("lang", "切换语言（中文 / English）"),
    ],
}


def get_bot_commands(lang: str = "en") -> list[BotCommand]:
    """Return Telegram BotCommand entries for the given language."""
    code = resolve_language(lang)
    return [
        BotCommand(command=cmd, description=desc)
        for cmd, desc in _BOT_COMMANDS[code]
    ]


_SUPPORTED_PLATFORMS: dict[str, list[str]] = {
    "en": [
        "YouTube",
        "SoundCloud",
        "Vimeo",
        "TikTok",
        "Twitter/X",
        "Instagram",
        "Reddit",
        "Twitch",
        "And 1000+ more via yt-dlp",
    ],
    "zh": [
        "YouTube",
        "SoundCloud",
        "Vimeo",
        "TikTok",
        "Twitter/X（支持图文/多图/视频混排）",
        "Instagram（支持图片/轮播/Reels/视频）",
        "Reddit",
        "Twitch",
        "以及 yt-dlp 支持的 1000+ 个其他平台",
    ],
}


def get_supported_platforms(lang: str = "en") -> list[str]:
    """Return the platform bullet list for /help."""
    return list(_SUPPORTED_PLATFORMS[resolve_language(lang)])


_QUALITY_LABELS: dict[str, dict[str, str]] = {
    "en": {
        "best": "🎬 Best",
        "1080": "1080p",
        "720": "720p",
        "480": "480p",
        "audio": "🎵 Audio (MP3)",
    },
    "zh": {
        "best": "🎬 最佳画质",
        "1080": "1080p",
        "720": "720p",
        "480": "480p",
        "audio": "🎵 仅音频 (MP3)",
    },
}


def quality_choice_label(value: str, lang: str = "en") -> str:
    """Localized button label for a quality-picker value."""
    code = resolve_language(lang)
    return _QUALITY_LABELS[code].get(value, value)


_FORMAT_LABELS: dict[str, dict[str, str]] = {
    "en": {"auto": "auto", "video": "video", "audio": "audio"},
    "zh": {"auto": "自动", "video": "视频", "audio": "音频"},
}


def format_label(fmt_value: str, lang: str = "en") -> str:
    """Localized display name for MediaFormat values."""
    code = resolve_language(lang)
    return _FORMAT_LABELS[code].get(fmt_value, fmt_value)


_STATUS_LABELS: dict[str, dict[str, str]] = {
    "en": {
        "queued": "queued",
        "downloading": "downloading",
        "processing": "processing",
        "uploading": "uploading",
        "completed": "completed",
        "failed": "failed",
        "cancelled": "cancelled",
    },
    "zh": {
        "queued": "排队中",
        "downloading": "下载中",
        "processing": "处理中",
        "uploading": "上传中",
        "completed": "已完成",
        "failed": "失败",
        "cancelled": "已取消",
    },
}


def status_label(status_value: str, lang: str = "en") -> str:
    """Localized display label for DownloadStatus values."""
    code = resolve_language(lang)
    return _STATUS_LABELS[code].get(status_value, status_value)


_MESSAGES: dict[str, dict[str, str]] = {
    "en": {
        "unauthorized": "⛔ You are not authorized to use this bot.",
        "start_welcome": (
            "👋 Welcome to Media Downloader Bot!\n\n"
            "Send me a URL to download media.\n"
            "Use /help for all commands, or /lang to switch language."
        ),
        "help_body": (
            "\n<b>Media Downloader Bot</b>\n\n"
            "Send me any media URL and I'll download and send it back to you.\n\n"
            "<b>Commands:</b>\n\n"
            "/start - Start the bot\n"
            "/help - Show help\n"
            "/audio - Switch to audio-only mode (MP3)\n"
            "/video - Switch to video download mode\n"
            "/formats &lt;url&gt; - Pick a download quality (buttons)\n"
            "/cancel &lt;task_id&gt; - Cancel a download\n"
            "/status - Show your active downloads\n"
            "/minimal on|off - Toggle minimal UI (no status messages, no caption on media)\n"
            "/topic lock|unlock|status - Restrict the bot to one forum topic in this group\n"
            "/lang [en|zh] - Switch language (English / 中文)\n\n"
            "<b>Supported Platforms:</b>\n"
        ),
        "audio_enabled": "🎵 Audio-only mode enabled. Downloads will be converted to MP3.",
        "video_enabled": "🎬 Video mode enabled. Downloads will include video when available.",
        "cancel_usage": "Usage: /cancel &lt;task_id&gt;\n\nUse /status to see active task IDs.",
        "cancel_ok": "✅ Task {task_id} cancelled.",
        "cancel_fail": (
            "❌ Could not cancel task {task_id}.\n"
            "Make sure the task is yours and still active."
        ),
        "status_header": "📊 Your Downloads:\n\n{summary}",
        "queue_empty": "No downloads yet.",
        "queue_total": "Total tasks: {total}",
        "queue_active": "Active: {active}/{limit}",
        "queue_rate_limit": "Rate limit reached. Max {limit} concurrent downloads per user.",
        "minimal_status": "Minimal UI mode is currently {state} for this chat.\nUsage: /minimal on|off",
        "minimal_state_on": "ON",
        "minimal_state_off": "OFF",
        "minimal_usage": "Usage: /minimal on|off",
        "minimal_on": (
            "🤫 Minimal UI mode enabled. Downloads will be sent with no "
            "status messages and no caption."
        ),
        "minimal_off": "✅ Minimal UI mode disabled. Normal status messages and captions restored.",
        "topic_group_only": "Topic locking only applies to group chats with forum topics enabled.",
        "topic_lock_outside": (
            "Send /topic lock from inside the topic you want the bot restricted to "
            '(this was sent outside a topic, e.g. in "General").'
        ),
        "topic_locked": (
            "🔒 Bot restricted to this topic (id {topic_id}) in this group.\n"
            "Other topics, including General, are now ignored. /topic unlock to undo."
        ),
        "topic_unlocked": "🔓 Topic restriction removed — the bot now responds in every topic here.",
        "topic_status_none": "No topic restriction set for this group.",
        "topic_status_locked": "🔒 Restricted to topic id {topic_id}.",
        "topic_usage": "Usage: /topic lock|unlock|status",
        "formats_usage": "Usage: /formats &lt;url&gt;\n\nExample: /formats https://youtube.com/watch?v=...",
        "invalid_url": "❌ Invalid URL.",
        "invalid_media_url": "❌ Invalid URL. Please provide a valid media URL.",
        "choose_quality": "🎚️ Choose a quality:",
        "picker_expired": "This picker has expired — send the link again.",
        "quality_selected": "✅ Selected: {label}",
        "lang_prompt": (
            "🌐 Current language: <b>English</b>\n\n"
            "Choose a language below (or run <code>/lang en</code> / <code>/lang zh</code>):"
        ),
        "lang_usage": "Usage: /lang en|zh",
        "lang_switched": "✅ Language switched to <b>English</b>. Commands, menu, and replies are now in English.",
        "queued_download": (
            "⏳ Queued download...\n"
            "Platform: {platform}\n"
            "Task ID: `{task_id}`\n"
            "Quality: {quality}"
        ),
        "sent_from_cache": "✅ Sent (from cache).\nTask: `{task_id}`",
        "waiting_slot": "⏳ Waiting for a free download slot...\nTask: `{task_id}`",
        "downloading": "📥 Downloading...\nTask: `{task_id}`",
        "processing": "🔄 Processing (merging/encoding)…\nTask: `{task_id}`",
        "downloading_bar": "📥 Downloading...\n`{bar}` {percent_str}",
        "eta_prefix": "ETA {eta}",
        "task_footer": "\nTask: `{task_id}`",
        "download_failed": "❌ Download failed\n\n{reason}",
        "no_media_downloaded": "No media files were downloaded",
        "done_media_files": "{count} media files",
        "done_summary": "✅ Done!\n{suffix}\nSize: {size_mb:.1f}MB",
        "upload_partial_fail": "❌ Uploaded {uploaded} of {total} files.\nSize: {size_mb:.1f}MB\n\n",
        "upload_exceeds_limit": "This exceeds the {limit_mb}MB upload limit.\n",
        "upload_local_api_hint": "Run the bundled Local Bot API Server to raise it to 2GB.",
        "upload_rejected": "Telegram rejected the file.",
        "cancelled": "🚫 Cancelled.\nTask: `{task_id}`",
        "generic_error": "❌ Error: {error}",
        "uploading_heartbeat": "📤 Uploading…{suffix} · {size_mb:.0f} MB\nTask: `{task_id}`",
        "nudge_send_url": "👋 Send me a URL to download media.\nUse /help for available commands.",
        "formats_cmd_usage": "Please provide a URL with /formats.\nExample: /formats https://youtube.com/watch?v=...",
        "fetching_formats": "🔍 Fetching available formats...",
        "formats_fetch_failed": "❌ Could not fetch formats. The video may not be available.",
    },
    "zh": {
        "unauthorized": "⛔ 你没有权限使用此机器人。",
        "start_welcome": (
            "👋 欢迎使用媒体下载机器人！\n\n"
            "直接发送媒体链接即可下载并回传。\n"
            "发送 /help 查看全部命令，发送 /lang 切换语言。"
        ),
        "help_body": (
            "\n<b>媒体下载机器人</b>\n\n"
            "发送任意支持的媒体链接，我会自动下载并回传给你。\n\n"
            "<b>可用命令：</b>\n\n"
            "/start - 启动机器人\n"
            "/help - 查看帮助与支持的平台\n"
            "/audio - 切换为仅音频模式（MP3）\n"
            "/video - 切换为视频下载模式\n"
            "/formats &lt;链接&gt; - 选择下载画质（按钮选择）\n"
            "/cancel &lt;任务ID&gt; - 取消指定下载任务\n"
            "/status - 查看当前下载任务状态\n"
            "/minimal on|off - 开关极简模式（不发状态消息、媒体不带文字说明）\n"
            "/topic lock|unlock|status - 限制机器人仅在当前群组话题响应\n"
            "/lang [zh|en] - 切换语言（中文 / English）\n\n"
            "<b>支持的平台：</b>\n"
        ),
        "audio_enabled": "🎵 已切换为仅音频模式，后续下载将自动转换为 MP3。",
        "video_enabled": "🎬 已切换为视频模式，可用时将下载视频。",
        "cancel_usage": "用法：/cancel &lt;任务ID&gt;\n\n发送 /status 可查看进行中的任务 ID。",
        "cancel_ok": "✅ 已取消任务 {task_id}。",
        "cancel_fail": (
            "❌ 无法取消任务 {task_id}。\n"
            "请确认该任务属于你且仍在运行中。"
        ),
        "status_header": "📊 你的下载状态：\n\n{summary}",
        "queue_empty": "暂无下载记录。",
        "queue_total": "任务总数：{total}",
        "queue_active": "进行中：{active}/{limit}",
        "queue_rate_limit": "已达到并发上限：每个用户最多同时进行 {limit} 个下载任务。",
        "minimal_status": "当前聊天的极简模式已{state}。\n用法：/minimal on|off",
        "minimal_state_on": "开启",
        "minimal_state_off": "关闭",
        "minimal_usage": "用法：/minimal on|off",
        "minimal_on": "🤫 已开启极简模式：下载时不再发送状态消息，媒体也不附加文字说明。",
        "minimal_off": "✅ 已关闭极简模式：已恢复正常状态提示与媒体说明。",
        "topic_group_only": "话题锁定仅适用于开启了话题功能的群组。",
        "topic_lock_outside": "请在需要锁定的具体话题内发送 /topic lock（不能在通用/话题外发送）。",
        "topic_locked": (
            "🔒 已将机器人限制在本群当前话题（ID: {topic_id}）。\n"
            "其他话题（含通用话题）的消息将被忽略。发送 /topic unlock 可解除。"
        ),
        "topic_unlocked": "🔓 已解除话题限制，机器人现在会响应本群所有话题。",
        "topic_status_none": "本群当前未设置话题限制。",
        "topic_status_locked": "🔒 当前已锁定至话题 ID: {topic_id}。",
        "topic_usage": "用法：/topic lock|unlock|status",
        "formats_usage": "用法：/formats &lt;链接&gt;\n\n示例：/formats https://youtube.com/watch?v=...",
        "invalid_url": "❌ 链接无效。",
        "invalid_media_url": "❌ 链接无效，请发送有效的媒体链接。",
        "choose_quality": "🎚️ 请选择下载画质：",
        "picker_expired": "该画质选择已过期，请重新发送链接。",
        "quality_selected": "✅ 已选择：{label}",
        "lang_prompt": (
            "🌐 当前语言：<b>中文</b>\n\n"
            "请点击下方按钮切换语言（也可输入 <code>/lang zh</code> 或 <code>/lang en</code>）："
        ),
        "lang_usage": "用法：/lang zh|en",
        "lang_switched": "✅ 已切换为<b>中文</b>，命令菜单、按钮及回复均已切换为中文。",
        "queued_download": (
            "⏳ 已加入下载队列...\n"
            "平台：{platform}\n"
            "任务 ID：`{task_id}`\n"
            "画质：{quality}"
        ),
        "sent_from_cache": "✅ 已发送（命中缓存）。\n任务：`{task_id}`",
        "waiting_slot": "⏳ 正在等待空闲下载通道...\n任务：`{task_id}`",
        "downloading": "📥 正在下载...\n任务：`{task_id}`",
        "processing": "🔄 正在处理（合并/转码中）…\n任务：`{task_id}`",
        "downloading_bar": "📥 正在下载...\n`{bar}` {percent_str}",
        "eta_prefix": "剩余 {eta}",
        "task_footer": "\n任务：`{task_id}`",
        "download_failed": "❌ 下载失败\n\n{reason}",
        "no_media_downloaded": "未下载到任何媒体文件",
        "done_media_files": "{count} 个媒体文件",
        "done_summary": "✅ 完成！\n{suffix}\n大小：{size_mb:.1f}MB",
        "upload_partial_fail": "❌ 已上传 {uploaded}/{total} 个文件。\n大小：{size_mb:.1f}MB\n\n",
        "upload_exceeds_limit": "文件大小超过了 {limit_mb}MB 的上传限制。\n",
        "upload_local_api_hint": "可启用内置 Local Bot API Server 将上传上限提升至 2GB。",
        "upload_rejected": "Telegram 拒绝接收该文件。",
        "cancelled": "🚫 已取消。\n任务：`{task_id}`",
        "generic_error": "❌ 出错：{error}",
        "uploading_heartbeat": "📤 正在上传…{suffix} · {size_mb:.0f} MB\n任务：`{task_id}`",
        "nudge_send_url": "👋 请发送媒体链接，我会帮你下载。\n发送 /help 查看所有命令。",
        "formats_cmd_usage": "请在 /formats 后附上链接。\n示例：/formats https://youtube.com/watch?v=...",
        "fetching_formats": "🔍 正在获取可用画质...",
        "formats_fetch_failed": "❌ 无法获取画质列表，该视频可能不可用。",
    },
}


def t(key: str, lang: str = "en", **kwargs) -> str:
    """Look up and format a localized string."""
    code = resolve_language(lang)
    template = _MESSAGES[code].get(key) or _MESSAGES["en"][key]
    return template.format(**kwargs) if kwargs else template
