import asyncio
import json
import logging
import os
import random
import re
from urllib.parse import urlparse

import requests


MEDIA_INFO_URL = "https://i.instagram.com/api/v1/media/{media_id}/info/"
SHORTCODE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
MIN_REQUEST_INTERVAL = 3.0
JITTER_RANGE = 1.5

logger = logging.getLogger(__name__)
_throttle_lock = asyncio.Lock()
_last_request_at = 0.0


class InstagramError(Exception):
    """Safe to show in Telegram: contains no cookies or response body."""


async def _throttle():
    global _last_request_at
    async with _throttle_lock:
        loop = asyncio.get_running_loop()
        wait = _last_request_at + MIN_REQUEST_INTERVAL + random.uniform(0, JITTER_RANGE) - loop.time()
        if wait > 0:
            await asyncio.sleep(wait)
        _last_request_at = loop.time()


def _safe_error_fields(data):
    if not isinstance(data, dict):
        return {}
    safe = {}
    if data.get("status") in ("ok", "fail"):
        safe["status"] = data["status"]
    for key in ("require_login", "spam", "checkpoint_required"):
        if isinstance(data.get(key), bool):
            safe[key] = data[key]
    for key in ("error", "error_code", "error_subcode"):
        if type(data.get(key)) is int:
            safe[key] = data[key]
    # Only known service messages; arbitrary text may contain private data.
    messages = (
        "Please wait a few minutes before you try again.",
        "login_required", "challenge_required", "checkpoint_required",
        "feedback_required", "CSRF token missing or incorrect",
    )
    if data.get("message") in messages:
        safe["message"] = data["message"]
    elif data.get("message"):
        safe["message_present"] = True
    if data.get("challenge"):
        safe["challenge_present"] = True
    return safe


def _read_response(response):
    content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
    if content_type not in ("application/json", "text/html", "text/plain", "application/x-javascript"):
        content_type = "other" if content_type else "missing"
    try:
        data = response.json()
    except ValueError:
        data = None

    safe = _safe_error_fields(data)
    if response.status_code != 200 or not isinstance(data, dict) or data.get("status") != "ok":
        diagnostic = (
            f"stage=media_info http_status={response.status_code} "
            f"content_type={content_type} error={json.dumps(safe, ensure_ascii=False)}"
        )
        logger.warning("instagram_request_failed %s", diagnostic)
        raise InstagramError(
            f"Instagram: не удалось получить статистику "
            f"(этап media_info, HTTP {response.status_code}, {content_type})."
        )
    return data


def extract_shortcode(url):
    parsed = urlparse(url)
    if parsed.hostname not in ("instagram.com", "www.instagram.com", "m.instagram.com"):
        raise InstagramError("Некорректная ссылка Instagram.")
    match = re.fullmatch(r"/(?:[^/]+/)?(?:reels?|p)/([A-Za-z0-9_-]+)/?", parsed.path)
    if not match:
        raise InstagramError("Некорректная ссылка Instagram.")
    return match.group(1)


def get_media_info(shortcode):
    # Read at request time: missing Instagram settings must not stop other platforms.
    cookie = os.getenv("INSTAGRAM_COOKIE")
    csrf = os.getenv("INSTAGRAM_CSRFTOKEN")
    if not cookie or not csrf:
        raise InstagramError("Не заданы INSTAGRAM_COOKIE / INSTAGRAM_CSRFTOKEN в окружении Render.")

    media_id = 0
    for char in shortcode:
        media_id = media_id * 64 + SHORTCODE_ALPHABET.index(char)

    headers = {
        "accept": "*/*",
        "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36",
        "x-ig-app-id": "936619743392459",
        "x-asbd-id": "359341",
        "x-ig-www-claim": "0",
        "origin": "https://www.instagram.com",
        "x-csrftoken": csrf,
        "cookie": cookie,
    }
    try:
        response = requests.get(
            MEDIA_INFO_URL.format(media_id=media_id),
            headers=headers,
            timeout=(10, 20),
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        logger.warning("instagram_request_failed stage=media_info network_error=%s", type(exc).__name__)
        raise InstagramError("Instagram: сетевая ошибка на этапе media_info.") from None

    data = _read_response(response)
    items = data.get("items") or []
    # Never use statistics from another reel, even if the server returns one.
    for item in items:
        if isinstance(item, dict) and item.get("code") == shortcode:
            return item
    raise InstagramError("Instagram: ответ media_info не содержит запрошенный рилс.")


def _count(value):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        return int(value)
    return None


def format_number(value):
    if value is None:
        return "—"
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}K"
    return str(value)


def calculate_er(views, likes, comments):
    if not views or likes is None or comments is None:
        return "—"
    return round((likes + comments) / views * 100, 2)


async def get_instagram_stats(url):
    shortcode = extract_shortcode(url)
    await _throttle()
    item = await asyncio.to_thread(get_media_info, shortcode)
    views = _count(item.get("play_count"))
    if views is None:
        raise InstagramError("Instagram: число просмотров не предоставлено (этап media_info).")
    likes = _count(item.get("like_count"))
    comments = _count(item.get("comment_count"))
    owner = item.get("user") or {}
    caption = (item.get("caption") or {}).get("text", "")
    return {
        "platform": "Instagram",
        "channel": owner.get("username") or "Instagram",
        "title": caption[:120] if caption else "Instagram Reel",
        "views": views,
        "reactions": format_number(likes),
        "comments": format_number(comments),
        "shares": "—",
        "er": calculate_er(views, likes, comments),
        "url": url,
        "views_raw": views,
        "likes_raw": likes,
        "comments_raw": comments,
        "owner_id": owner.get("pk"),
        "shortcode": shortcode,
    }
