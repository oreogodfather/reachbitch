import asyncio
import json
import os
import random
import re

import requests
from urllib.parse import quote


GRAPHQL_URL = "https://www.instagram.com/graphql/query"


INSTAGRAM_COOKIE = os.getenv("INSTAGRAM_COOKIE")
INSTAGRAM_CSRFTOKEN = os.getenv("INSTAGRAM_CSRFTOKEN")

if not INSTAGRAM_COOKIE or not INSTAGRAM_CSRFTOKEN:
    raise Exception(
        "Не заданы INSTAGRAM_COOKIE / INSTAGRAM_CSRFTOKEN в переменных окружения."
    )


HEADERS = {
    "accept": "*/*",
    "content-type": "application/x-www-form-urlencoded",
    "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36",
    "x-csrftoken": INSTAGRAM_CSRFTOKEN,
    "x-ig-app-id": "936619743392459",
    "Cookie": INSTAGRAM_COOKIE,
}


PROFILE_DOC_ID = "27234427476213202"
SHORTCODE_DOC_ID = "24368985919464652"

# Минимальный интервал между запросами к Instagram — при массовом рефреше
# (много ссылок разом) burst запросов без пауз ловит рейт-лимит/softban.
# Лучше пусть рефреш идет медленнее, но стабильно не триггерит антибот.
MIN_REQUEST_INTERVAL = 3.0

# Случайный доп. интервал сверху MIN_REQUEST_INTERVAL — сглаживает
# паттерн запросов, чтобы интервалы не были одинаковыми (это тоже
# один из признаков автоматизации).
JITTER_RANGE = 1.5

_throttle_lock = asyncio.Lock()
_last_request_at = 0.0


async def _throttle():

    global _last_request_at

    async with _throttle_lock:

        now = asyncio.get_event_loop().time()
        min_interval = MIN_REQUEST_INTERVAL + random.uniform(0, JITTER_RANGE)
        wait = _last_request_at + min_interval - now

        if wait > 0:
            await asyncio.sleep(wait)

        _last_request_at = asyncio.get_event_loop().time()


def _graphql_post(payload):

    response = requests.post(
        GRAPHQL_URL,
        headers=HEADERS,
        data=payload,
        timeout=20
    )

    response.raise_for_status()

    try:
        return response.json()
    except ValueError:
        # Инстаграм иногда отдает 200 с пустым/не-JSON телом — это рейт-лимит
        # или временный softban аккаунта, а не проблема конкретной ссылки.
        preview = response.text[:200].replace("\n", " ")
        raise Exception(
            f"Instagram вернул не-JSON ответ (похоже на рейт-лимит), "
            f"тело: {preview!r}"
        )


def format_number(value):

    if value is None:
        return "—"

    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"

    if value >= 1_000:
        return f"{value / 1_000:.1f}K"

    return str(value)


def extract_shortcode(url):

    url = url.split("?")[0]

    match = re.search(
        r"instagram\.com/(?:[^/]+/)?(?:reels?|p)/([^/?]+)",
        url
    )

    if not match:
        raise Exception("Invalid instagram url")

    return match.group(1)


def create_shortcode_payload(shortcode):

    variables = json.dumps({
        "shortcode": shortcode
    })

    encoded = quote(variables)

    return (
        "av=0"
        "&__d=www"
        "&__user=0"
        "&__a=1"
        "&__req=u"
        "&dpr=1"
        "&fb_api_caller_class=RelayModern"
        "&fb_api_req_friendly_name=PolarisPostRootQuery"
        "&server_timestamps=true"
        f"&variables={encoded}"
        f"&doc_id={SHORTCODE_DOC_ID}"
    )


def get_shortcode_info(shortcode):

    payload = create_shortcode_payload(shortcode)

    return _graphql_post(payload)


def get_profile_reels(user_id, max_id=None):

    data = {
        "include_feed_video": True,
        "page_size": 100,
        "target_user_id": str(user_id)
    }

    if max_id:
        data["max_id"] = max_id

    payload = {
        "fb_api_req_friendly_name":
        "PolarisProfileReelsTabContentQuery",

        "doc_id": PROFILE_DOC_ID,

        "variables": json.dumps({"data": data})
    }

    return _graphql_post(payload)


def find_media_by_shortcode(edges, shortcode):

    for edge in edges:

        media = edge["node"]["media"]

        if media["code"] == shortcode:
            return media

    return None


MAX_PROFILE_PAGES = 10


def find_media_in_profile(owner_id, shortcode):
    """
    Инстаграм отдает клипы профиля постранично (курсором), реальный размер
    страницы часто меньше запрошенного page_size — поэтому нужный рил может
    быть не на первой странице. Идем по страницам, пока не найдем рил или
    не кончится профиль.
    """

    cursor = None

    for _ in range(MAX_PROFILE_PAGES):

        profile = get_profile_reels(owner_id, max_id=cursor)

        connection = (
            profile["data"]
            ["xdt_api__v1__clips__user__connection_v2"]
        )

        media = find_media_by_shortcode(connection["edges"], shortcode)

        if media:
            return media

        page_info = connection.get("page_info") or {}

        if not page_info.get("has_next_page"):
            break

        cursor = page_info.get("end_cursor")

        if not cursor:
            break

    return None


def calculate_er(views, likes, comments):

    if not views:
        return 0

    return round((likes + comments) / views * 100, 2)


async def get_instagram_stats(url):

    shortcode = extract_shortcode(url)

    #
    # Первый GraphQL
    #

    await _throttle()

    # requests.post внутри синхронный и блокирует event loop бота целиком —
    # уносим в отдельный поток, чтобы на время запроса бот мог отвечать
    # на другие сообщения (и на health-check хостинга).
    reel = await asyncio.to_thread(get_shortcode_info, shortcode)

    item = (
        reel["data"]
        ["xdt_api__v1__media__shortcode__web_info"]
        ["items"][0]
    )

    owner = item["user"]

    owner_id = owner["pk"]

    username = owner["username"]

    caption = ""

    if item.get("caption"):
        caption = item["caption"].get("text", "")

    likes = item.get("like_count", 0)

    comments = item.get("comment_count", 0)

    #
    # Второй GraphQL
    #

    # Инстаграм иногда отдает пустую/неполную страницу клипов с первого
    # раза — это не значит, что рила там нет, поэтому пробуем еще раз
    # перед тем как сдаться.

    await _throttle()

    media = await asyncio.to_thread(find_media_in_profile, owner_id, shortcode)

    if not media:
        await asyncio.sleep(2)
        await _throttle()
        media = await asyncio.to_thread(find_media_in_profile, owner_id, shortcode)

    if not media:
        raise Exception("Reel not found in profile")

    views = media.get("play_count", 0)

    return {
        "platform": "Instagram",
        "channel": username,
        "title": caption[:120] if caption else "Instagram Reel",
        "views": views,
        "reactions": format_number(likes),
        "comments": format_number(comments),
        "shares": "—",
        "er": calculate_er(views, likes, comments),
        "url": url,

        #
        # пригодится потом
        #

        "views_raw": views,
        "likes_raw": likes,
        "comments_raw": comments,
        "owner_id": owner_id,
        "shortcode": shortcode,
    }
