"""Public MAX placement counts from MegaStat. No account or API key required."""
import asyncio
import base64
import binascii
from datetime import datetime, timezone
from functools import lru_cache
import re
import threading
import time
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

_ORIGIN = "https://mega-stat.ru"
_HOSTS = {"max.ru", "www.max.ru", "web.max.ru"}
_POST = re.compile(r"/([A-Za-z0-9_][A-Za-z0-9_.-]{0,99})/([A-Za-z0-9_-]{11}|[0-9]{12,20})/?")
# MegaStat embeds the post and the time of its counter sample in the page.
# Read only known fields without executing any JavaScript.
_POST_DATA = re.compile(
    r'\bpost:(?:\$R\[\d+\]=)?\{channelId:"(-?\d+)",messageId:"(\d+)",url:"([^"]+)"'
)
_SAMPLE = re.compile(
    r',views:(\d+),reactions:(\d+|null),forwards:(?:\d+|null),'
    r'comments:(?:\d+|null),observedAt:"([^"]{16,40})"'
)
_LOCK = threading.Lock()
_next = 0.0


class MaxError(Exception):
    """A safe message for the Telegram card."""


def parse_max_url(url):
    p = urlparse(url)
    m = _POST.fullmatch(p.path)
    if p.scheme not in {"https", "http"} or p.netloc.lower() not in _HOSTS or not m or p.params:
        raise MaxError("MAX: нужна публичная ссылка на конкретную публикацию.")
    channel, code = m.groups()
    if channel.lower() in {"join", "invite", "share", "login", "bot"}:
        raise MaxError("MAX: ссылка-приглашение не поддерживается.")
    if len(code) == 11:
        try:
            raw = base64.b64decode(code + "=", altchars=b"-_", validate=True)
        except (ValueError, binascii.Error):
            raise MaxError("MAX: неверный код публикации.") from None
        if base64.urlsafe_b64encode(raw).decode().rstrip("=") != code:
            raise MaxError("MAX: неверный код публикации.")
        mid = int.from_bytes(raw, "big")
    else:
        mid = int(code)
    return channel, code, mid


def _document(path):
    global _next
    # Public HTML only, one request at a time, including on simultaneous refreshes.
    with _LOCK:
        delay = _next - time.monotonic()
        if delay > 2.2:
            raise MaxError("MAX: источник временно ограничил запросы. Обнови позже.")
        if delay > 0:
            time.sleep(delay)
        _next = time.monotonic() + 2.1
        try:
            with requests.Session() as session:
                session.trust_env = False
                res = session.get(_ORIGIN + path, timeout=(5, 12), allow_redirects=False)
        except requests.RequestException:
            raise MaxError("MAX: нет ответа от источника.") from None
        if res.status_code in (403, 429, 503):
            retry = res.headers.get('Retry-After', '')
            seconds = int(retry) if re.fullmatch(r'\d{1,8}', retry) else 120
            _next = time.monotonic() + max(seconds, 3)
            raise MaxError("MAX: источник временно ограничил запросы. Обнови позже.")
        if res.status_code != 200 or 'text/html' not in res.headers.get("Content-Type","").lower():
            raise MaxError("MAX: статистика публикации недоступна.")
        return BeautifulSoup(res.content, "html.parser", from_encoding="utf-8")


@lru_cache(maxsize=512)
def _channel_id(channel, hour):
    doc = _document("/c/" + channel)
    ids = set()
    # Charts and mentions can link to posts from other channels.
    links = doc.select(".publication-feed .publication-card .publication-meta a[href]")
    for a in links or doc.select("a[href]"):
        target = urlparse(a["href"])
        if target.netloc and target.netloc.lower() != 'mega-stat.ru':
            continue
        m = re.fullmatch(r"/post/(-?\d{1,22})/\d{1,22}/?", target.path)
        if m:
            ids.add(m.group(1))
    if len(ids) != 1:
        raise MaxError("MAX: не удалось однозначно определить канал.")
    return ids.pop()


def _counter(block, labels):
    values = set()
    for name in block.select("dl dt"):
        if name.get_text(" ",strip=True).casefold() not in labels:
            continue
        field = name.find_next_sibling("dd")
        if field is None:
            continue
        raw = field.get_text(" ",strip=True)
        if re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?:[ \u00a0\u202f][0-9]{3})+)",raw):
            values.add(int("".join(raw.split())))
    return values.pop() if len(values) == 1 else None


def _observed_at(doc, source_url, post_url, views, likes):
    """Return a timestamp only for the same post and counters as the visible card."""
    for script in doc.find_all("script", src=False):
        data = script.string or ""
        if "observedAt" not in data:
            continue
        posts = _POST_DATA.findall(data)
        samples = _SAMPLE.findall(data)
        if len(posts) != 1 or len(samples) != 1:
            continue
        cid, mid, url = posts[0]
        if source_url != f"{_ORIGIN}/post/{cid}/{mid}" or url != post_url:
            continue
        seen_views, seen_likes, stamp = samples[0]
        if seen_views != str(views) or (likes is not None and seen_likes != str(likes)):
            continue
        try:
            dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            continue
        if dt.tzinfo is not None and dt <= datetime.now(timezone.utc):
            return dt.isoformat()
    return None


def _parse_document(doc, channel, code, source_url):
    main = doc.select_one("main")
    blocks = []
    if main:
        for a in main.select("a[href]"):
            try:
                slug, candidate, _ = parse_max_url(a["href"])
            except (MaxError,ValueError):
                continue
            if slug.lower() != channel.lower() or candidate != code:
                continue
            block = a.find_parent("li")
            if block is not None and block.select_one("dl") and all(block is not b for b in blocks):
                blocks.append(block)
    if len(blocks) != 1:
        raise MaxError("MAX: точное совпадение ссылки на публикацию не подтверждено.")
    block = blocks[0]
    views = _counter(block, {"просмотры"})
    if views is None:
        raise MaxError("MAX: точное число просмотров недоступно.")
    likes = _counter(block, {"реакции"})
    comments = _counter(block, {"комментарии"})
    shares = _counter(block, {"пересылки"})
    title = channel
    for a in main.select("a[href]"):
        if urlparse(a["href"]).path.rstrip("/").lower() == "/c/" + channel.lower():
            title = a.get_text(' ',strip=True)[:110] or channel
            break
    posted = block.find("time")
    post_url = f"https://max.ru/{channel}/{code}"
    return dict(platform="MAX", channel=title, url=post_url,
                views=views, views_raw=views, likes_raw=likes, comments_raw=comments,
                shares_raw=shares, reactions=str(likes) if likes is not None else "—",
                comments=str(comments) if comments is not None else "—",
                shares=str(shares) if shares is not None else "—",
                er=round(100*likes/views,2) if views and likes is not None else None,
                source_url=source_url, observed_at=_observed_at(doc, source_url, post_url, views, likes),
                published_at=posted.get("datetime") if posted else None,
                fetched_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))


def _fetch(url):
    channel, code, mid = parse_max_url(url)
    cid = _channel_id(channel, int(time.time() // 3600))
    path = f"/post/{cid}/{mid}"
    return _parse_document(_document(path), channel, code, _ORIGIN + path)


async def get_max_stats(url):
    return await asyncio.to_thread(_fetch, url)
