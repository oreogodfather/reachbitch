"""Instagram: exact reel metadata + its play_count in the author's Reels feed."""
import asyncio
from http.cookies import CookieError, SimpleCookie
import json
import logging
import os
import random
import re
import threading
import time
from urllib.parse import urlparse

from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException


BASE_URL = 'https://www.instagram.com'
GRAPHQL_URL = BASE_URL + '/api/graphql'
SHORTCODE_DOC_ID = '24368985919464652'
PROFILE_DOC_ID = '29460803340213850'
PROFILE_PAGE_SIZE = 12
MAX_PROFILE_PAGES = 10
MIN_REQUEST_INTERVAL = 3.0
JITTER_RANGE = 1.5
TOKEN_REFRESH_INTERVAL = 20 * 60

logger = logging.getLogger(__name__)
_fetch_lock = threading.Lock()
_last_request_at = 0.0
_client = None


class InstagramError(Exception):
    """Safe to show in Telegram; no cookies, tokens or response bodies."""


def _safe_error_fields(data):
    if not isinstance(data, dict):
        return {}
    safe = {}
    if data.get('status') in ('ok', 'fail'):
        safe['status'] = data['status']
    for key in ('require_login', 'spam', 'checkpoint_required'):
        if isinstance(data.get(key), bool):
            safe[key] = data[key]
    for key in ('error', 'error_code', 'error_subcode'):
        if type(data.get(key)) is int:
            safe[key] = data[key]
    messages = (
        'Please wait a few minutes before you try again.', 'login_required',
        'challenge_required', 'checkpoint_required', 'feedback_required',
        'CSRF token missing or incorrect',
    )
    if data.get('message') in messages:
        safe['message'] = data['message']
    elif data.get('message'):
        safe['message_present'] = True
    if data.get('challenge'):
        safe['challenge_present'] = True
    if data.get('errors'):
        safe['graphql_errors_present'] = True
    return safe


def _safe_redirect_target(location):
    """Classify redirects without exposing query strings or path tokens."""
    if not location:
        return 'missing'
    try:
        parsed = urlparse(location)
        if parsed.scheme not in ('', 'http', 'https'):
            return 'other'
        if parsed.hostname and parsed.hostname not in (
            'instagram.com', 'www.instagram.com', 'i.instagram.com', 'm.instagram.com'
        ):
            return 'external'
        path = parsed.path.rstrip('/')
        for prefix, label in (
            ('/accounts/login', 'instagram_login'),
            ('/challenge', 'instagram_challenge'),
            ('/checkpoint', 'instagram_checkpoint'),
            ('/accounts/consent', 'instagram_consent'),
        ):
            if path == prefix or path.startswith(prefix + '/'):
                return label
        return 'instagram_home' if path in ('', '/') else 'other'
    except ValueError:
        return 'invalid'


def _failure_hint(status, data, target, session_cleared):
    """Only explicit login signals warrant asking for replacement cookies."""
    data = data if isinstance(data, dict) else {}
    signals = [data.get('message'), data.get('error_type'), data.get('error')]
    errors = data.get('errors')
    if isinstance(errors, list):
        for error in errors:
            if isinstance(error, dict):
                signals.append(error.get('message'))
                if isinstance(error.get('extensions'), dict):
                    signals.append(error['extensions'].get('code'))
    codes = {s.strip().lower() for s in signals if isinstance(s, str)}
    if (target in ('instagram_checkpoint', 'instagram_challenge', 'instagram_consent')
            or data.get('challenge') or data.get('checkpoint_required') is True
            or codes & {'challenge_required', 'checkpoint_required', 'consent_required'}):
        return 'Instagram: пройди проверку аккаунта в приложении и повтори запрос.'
    if (status == 429 or data.get('spam') is True
            or codes & {'feedback_required', 'rate_limit_error', 'please wait a few minutes before you try again.'}):
        return 'Instagram ограничил запросы. Попробуй позже.'
    if (target == 'instagram_login' or data.get('require_login') is True
            or 'login_required' in codes or session_cleared):
        return 'Instagram просит войти заново. Обнови cookies в Render.'
    if target == 'instagram_home':
        return 'Instagram перенаправил на главную. Повтори запрос позже.'
    if status in (401, 403):
        return f'Instagram отклонил запрос (HTTP {status}). Проверь вход в аккаунт.'
    return None


def _fail(response, stage, data=None, *, session_cleared=False):
    content_type = response.headers.get('content-type', '').split(';', 1)[0].lower()
    if content_type not in (
        'application/json', 'text/html', 'text/plain', 'text/javascript',
        'application/x-javascript',
    ):
        content_type = 'other' if content_type else 'missing'
    safe = _safe_error_fields(data)
    if session_cleared:
        safe['session_cleared'] = True
    target = None
    if 300 <= response.status_code < 400:
        target = _safe_redirect_target(response.headers.get('location'))
        safe['redirect_target'] = target
    logger.warning('instagram_request_failed stage=%s http_status=%s content_type=%s error=%s',
                   stage, response.status_code, content_type, json.dumps(safe, ensure_ascii=False))
    hint = _failure_hint(response.status_code, data, target, session_cleared)
    if hint:
        raise InstagramError(hint)
    redirect = f', redirect={target}' if target else ''
    raise InstagramError(
        f'Instagram: не удалось получить статистику '
        f'(этап {stage}, HTTP {response.status_code}, {content_type}{redirect}).'
    )


def _json_body(response):
    raw = response.text.lstrip()
    if raw.startswith('for (;;);'):
        raw = raw[9:]
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _read_response(response, stage, *, session_cleared=False):
    data = _json_body(response)
    if (session_cleared or response.status_code != 200 or not isinstance(data, dict)
            or data.get('status') == 'fail' or data.get('error') or data.get('errors')
            or data.get('require_login') is True or data.get('checkpoint_required') is True
            or not isinstance(data.get('data'), dict)):
        _fail(response, stage, data, session_cleared=session_cleared)
    return data['data']


def extract_shortcode(url):
    parsed = urlparse(url)
    if parsed.scheme not in ('http', 'https') or parsed.hostname not in (
        'instagram.com', 'www.instagram.com', 'm.instagram.com'
    ):
        raise InstagramError('Некорректная ссылка Instagram.')
    match = re.fullmatch(r'/(?:[^/]+/)?(?:reels?|p)/([A-Za-z0-9_-]+)/?', parsed.path)
    if not match:
        raise InstagramError('Некорректная ссылка Instagram.')
    return match.group(1)


def _parse_cookie(raw):
    if not raw:
        raise InstagramError('Не задан INSTAGRAM_COOKIE в окружении Render.')
    if '\n' in raw or '\r' in raw:
        raise InstagramError('INSTAGRAM_COOKIE должен содержать одну строку Cookie.')
    parsed = SimpleCookie()
    try:
        parsed.load(raw)
    except CookieError:
        raise InstagramError('Некорректный формат INSTAGRAM_COOKIE.') from None
    if not all(parsed.get(k) and parsed[k].value for k in ('sessionid', 'csrftoken', 'ds_user_id')):
        raise InstagramError('В INSTAGRAM_COOKIE нужны sessionid, csrftoken и ds_user_id.')
    return parsed


class _InstagramClient:
    def __init__(self, raw_cookie, shortcode):
        parsed = _parse_cookie(raw_cookie)
        self.raw_cookie = raw_cookie
        self.viewer_id = parsed['ds_user_id'].value
        self.session = requests.Session(impersonate='chrome')
        for name, morsel in parsed.items():
            self.session.cookies.set(name, morsel.coded_value, domain='.instagram.com', path='/')
        self.session.headers.update({
            'accept': '*/*', 'accept-language': 'en-US,en;q=0.9',
            'x-ig-app-id': '936619743392459', 'origin': BASE_URL,
            'referer': BASE_URL + '/reels/' + shortcode + '/',
        })
        try:
            self.refresh_tokens(shortcode)
        except Exception:
            self.session.close()
            raise

    def refresh_tokens(self, shortcode):
        # Refresh the page tokens in the existing jar, including server-side cookie rotations.
        reel_url = BASE_URL + '/reels/' + shortcode + '/'
        self.session.headers['referer'] = reel_url
        stage = 'session'
        response = self._request('GET', reel_url, stage)
        if (response.status_code == 302
                and _safe_redirect_target(response.headers.get('location')) == 'instagram_home'
                and self.session.cookies.get_dict().get('sessionid')):
            # One GET to a fixed origin. Never forward a Location query or follow further redirects.
            stage = 'session_home'
            response = self._request('GET', BASE_URL + '/', stage)
        jar = self.session.cookies.get_dict()
        if response.headers.get('content-type', '').lower().startswith('application/json'):
            # The bootstrap expects an HTML document. A JSON error may still be HTTP 200.
            _fail(response, stage, _json_body(response), session_cleared=not jar.get('sessionid'))
        if response.status_code != 200 or not jar.get('sessionid'):
            _fail(response, stage, session_cleared=not jar.get('sessionid'))
        if not jar.get('csrftoken') or jar.get('ds_user_id') != self.viewer_id:
            raise InstagramError('Instagram: проверь вход и аккаунт, с которого скопированы cookies.')
        tokens = {}
        for name in ('DTSGInitialData', 'LSD'):
            match = re.search(r'"' + name + r'",\[\],\{"token":"([^"\n]+)"', response.text)
            if match:
                try:
                    tokens[name] = json.loads('"' + match.group(1) + '"')
                except ValueError:
                    pass
        if not all(tokens.get(name) for name in ('DTSGInitialData', 'LSD')):
            logger.warning('instagram_session_incomplete stage=%s', stage)
            raise InstagramError('Instagram: не удалось подтвердить вход. Повтори запрос позже.')
        self.dtsg = tokens['DTSGInitialData']
        self.lsd = tokens['LSD']
        self.tokens_at = time.monotonic()

    def _request(self, method, url, stage, **kwargs):
        # All calls, including pagination, run under _fetch_lock and share this limit.
        global _last_request_at
        wait = _last_request_at + MIN_REQUEST_INTERVAL + random.uniform(0, JITTER_RANGE) - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_request_at = time.monotonic()
        try:
            return self.session.request(method, url, timeout=(10, 20), allow_redirects=False, **kwargs)
        except RequestException as exc:
            logger.warning('instagram_request_failed stage=%s network_error=%s', stage, type(exc).__name__)
            raise InstagramError(f'Instagram: сетевая ошибка на этапе {stage}.') from None

    def query(self, stage, doc_id, friendly, variables):
        # CSRF follows the same cookie jar; a stale second Render variable cannot override it.
        csrf = self.session.cookies.get_dict().get('csrftoken', '')
        response = self._request('POST', GRAPHQL_URL, stage, headers={
            'x-csrftoken': csrf, 'x-fb-lsd': self.lsd, 'x-fb-friendly-name': friendly,
        }, data={
            'av': self.viewer_id, '__user': '0', '__a': '1', '__d': 'www',
            'fb_api_caller_class': 'RelayModern', 'server_timestamps': 'true',
            'fb_api_req_friendly_name': friendly, 'doc_id': doc_id,
            'variables': json.dumps(variables), 'fb_dtsg': self.dtsg, 'lsd': self.lsd,
            'jazoest': '2' + str(sum(ord(c) for c in self.dtsg)),
        })
        return _read_response(response, stage, session_cleared=not self.session.cookies.get_dict().get('sessionid'))


def _profile_connection(data):
    user = data.get('fetch__XDTUserDict')
    connection = user.get('clips_connection') if isinstance(user, dict) else None
    if not isinstance(connection, dict):
        connection = data.get('xdt_api__v1__clips__user__connection_v2')
    if not isinstance(connection, dict) or not isinstance(connection.get('edges'), list):
        raise InstagramError('Instagram: лента автора не предоставлена (этап profile).')
    return connection


def _find_profile_media(client, owner_id, shortcode):
    cursor = None
    seen_cursors = set()
    for _ in range(MAX_PROFILE_PAGES):
        args = {'include_feed_video': True, 'page_size': PROFILE_PAGE_SIZE,
                'target_user_id': str(owner_id)}
        variables = {
            'data': args, 'user_id': str(owner_id),
            '__relay_internal__pv__PolarisProductTagIndicatorEnabledrelayprovider': False,
            '__relay_internal__pv__PolarisShortDramaEnabledrelayprovider': True,
        }
        if cursor:
            # This connection uses Relay pagination; data.max_id repeats page one.
            variables.update(after=cursor, before=None, first=PROFILE_PAGE_SIZE, last=None)
        data = client.query('profile', PROFILE_DOC_ID, 'PolarisProfileReelsTabContentQuery', variables)
        connection = _profile_connection(data)
        for edge in connection['edges']:
            node = edge.get('node') if isinstance(edge, dict) else None
            media = node.get('media') if isinstance(node, dict) else None
            if isinstance(media, dict) and media.get('code') == shortcode:
                return media
        page = connection.get('page_info') or {}
        cursor = page.get('end_cursor')
        if not page.get('has_next_page') or not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
            break
        seen_cursors.add(cursor)
    raise InstagramError('Instagram: рилс не найден в проверенных страницах ленты автора (этап profile).')


def _fetch_reel(shortcode):
    global _client
    with _fetch_lock:
        raw_cookie = os.getenv('INSTAGRAM_COOKIE', '').strip()
        if _client is not None and raw_cookie != _client.raw_cookie:
            _client.session.close()
            _client = None
        try:
            if _client is None:
                _client = _InstagramClient(raw_cookie, shortcode)
            elif time.monotonic() - _client.tokens_at >= TOKEN_REFRESH_INTERVAL:
                _client.refresh_tokens(shortcode)
            data = _client.query('shortcode', SHORTCODE_DOC_ID, 'PolarisPostRootQuery', {'shortcode': shortcode})
            info = data.get('xdt_api__v1__media__shortcode__web_info') or {}
            items = info.get('items') if isinstance(info, dict) else None
            item = next((x for x in items if isinstance(x, dict) and x.get('code') == shortcode), None) if isinstance(items, list) else None
            if item is None:
                raise InstagramError('Instagram: ответ не содержит запрошенный рилс (этап shortcode).')
            owner = item.get('user') or {}
            if not isinstance(owner, dict) or not owner.get('pk'):
                raise InstagramError('Instagram: не удалось определить автора рилса (этап shortcode).')
            _client.session.headers['referer'] = BASE_URL + '/' + owner.get('username', '') + '/reels/'
            media = _find_profile_media(_client, owner['pk'], shortcode)
            return item, media
        except InstagramError:
            if _client is not None:
                _client.session.close()
                _client = None
            raise


def _count(value):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r'[0-9]+', value):
        return int(value)
    return None


def format_number(value):
    if value is None:
        return '—'
    if value >= 1_000_000:
        return f'{value / 1_000_000:.1f}M'
    if value >= 1_000:
        return f'{value / 1_000:.1f}K'
    return str(value)


def calculate_er(views, likes, comments):
    if not views or likes is None or comments is None:
        return '—'
    return round((likes + comments) / views * 100, 2)


async def get_instagram_stats(url):
    shortcode = extract_shortcode(url)
    item, media = await asyncio.to_thread(_fetch_reel, shortcode)
    views = _count(media.get('play_count'))
    if views is None:
        raise InstagramError('Instagram: число просмотров не предоставлено (этап profile).')
    likes = _count(item.get('like_count'))
    comments = _count(item.get('comment_count'))
    owner = item.get('user') or {}
    caption = item.get('caption') or {}
    text = caption.get('text') if isinstance(caption, dict) else ''
    return {
        'platform': 'Instagram', 'channel': owner.get('username') or 'Instagram',
        'title': text[:120] if isinstance(text, str) and text else 'Instagram Reel',
        'views': views, 'reactions': format_number(likes), 'comments': format_number(comments),
        'shares': '—', 'er': calculate_er(views, likes, comments), 'url': url,
        'views_raw': views, 'likes_raw': likes, 'comments_raw': comments,
        'owner_id': owner.get('pk'), 'shortcode': shortcode,
    }
