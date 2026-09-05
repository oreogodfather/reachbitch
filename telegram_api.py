import time

from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.types import PeerChannel
from urllib.parse import urlparse
from dotenv import load_dotenv
import os

load_dotenv()

API_ID = int(os.getenv("API_ID"))
API_HASH = os.getenv("API_HASH")
STRING_SESSION = os.getenv("STRING_SESSION")

client = TelegramClient(
    StringSession(STRING_SESSION),
    API_ID,
    API_HASH
)

# Telegram банит ResolveUsernameRequest (FloodWaitError) при частых повторных
# резолвах одного и того же @username — например при регулярных обновлениях
# статистики по одним и тем же ссылкам. Кэшируем entity по юзернейму/id на
# время жизни процесса, чтобы не резолвить канал заново на каждый запрос.
_entity_cache = {}
ENTITY_CACHE_TTL = 3600  # entity каналов не меняются часто, час — с запасом


async def _resolve_entity(channel):

    cache_key = channel if isinstance(channel, str) else channel.channel_id

    cached = _entity_cache.get(cache_key)

    if cached and (time.time() - cached[1]) < ENTITY_CACHE_TTL:
        return cached[0]

    entity = await client.get_entity(channel)

    _entity_cache[cache_key] = (entity, time.time())

    return entity


async def start_telegram_client():

    if not client.is_connected():

        await client.connect()

    if not await client.is_user_authorized():

        raise Exception("StringSession недействительна")

    print("✅ Telethon подключен")


def format_number(value):

    if value is None:
        return "—"

    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"

    if value >= 1_000:
        return f"{value / 1_000:.1f}K"

    return str(value)


async def get_telegram_stats(url: str):

    if not client.is_connected():
        await client.connect()

    parsed = urlparse(url)

    parts = parsed.path.strip("/").split("/")

    # Приватные каналы отдаются ссылкой вида t.me/c/<internal_id>/<post_id> —
    # там нет юзернейма, только внутренний числовой id канала.
    if len(parts) == 3 and parts[0] == "c":
        channel = PeerChannel(int(parts[1]))
        post_id = int(parts[2])

    elif len(parts) == 2:
        channel = parts[0]
        post_id = int(parts[1])

    else:
        raise Exception("Неверная ссылка")

    entity = await _resolve_entity(channel)

    message = await client.get_messages(
        entity,
        ids=post_id
    )

    if message is None:
        raise Exception("Пост не найден")

    channel_name = entity.title

    views = message.views or 0

    shares = message.forwards or 0

    comments = 0

    if message.replies:
        comments = message.replies.replies or 0

    reactions_total = 0

    if message.reactions:
        for reaction in message.reactions.results:
            reactions_total += reaction.count

    er = 0

    if views > 0:
        er = round(
            reactions_total / views * 100,
            2
        )

    return {

        "platform": "Telegram",

        "channel": channel_name,

        "views": views,

        "views_raw": views,

        "reactions": format_number(reactions_total),

        "shares": format_number(shares),

        "comments": format_number(comments),

        "er": er,

        "url": url

    }