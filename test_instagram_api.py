"""Offline regression tests; never start polling or make live HTTP requests."""
import ast
import asyncio
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
import html
import io
import json
import os
from pathlib import Path
import re
from types import SimpleNamespace
import traceback
import unittest
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from requests.cookies import RequestsCookieJar
from curl_cffi.requests.exceptions import RequestException
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

import instagram_api as ig

URL = 'https://www.instagram.com/reel/DeKGnBvqrev/?stkn=test'
ITEM = {'code': 'DeKGnBvqrev', 'play_count': 999999, 'like_count': 2342,
        'comment_count': 66, 'user': {'pk': '123', 'username': 'example'},
        'caption': {'text': 'Example reel'}}
PROFILE_ITEM = {**ITEM, 'play_count': 107526}
BOOTSTRAP = '<script>["DTSGInitialData",[],{"token":"test-dtsg"}],["LSD",[],{"token":"test-lsd"}]</script>'


def response(status=200, data=None, body=None, content_type='text/javascript'):
    return SimpleNamespace(status_code=status, text=body if body is not None else json.dumps(data),
                           headers={'content-type': content_type})


def profile_data(items, cursor=None):
    return {'fetch__XDTUserDict': {'clips_connection': {
        'edges': [{'node': {'media': item}} for item in items],
        'page_info': {'has_next_page': cursor is not None, 'end_cursor': cursor},
    }}}


class InstagramChecks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        ig._client = None
        ig._last_request_at = 0
        self.item = dict(ITEM)
        self.profile_item = dict(PROFILE_ITEM)
        self.pages = []
        self.env = patch.dict(os.environ, {'INSTAGRAM_COOKIE': 'sessionid=test-session; csrftoken=test-csrf; ds_user_id=456',
                                          'INSTAGRAM_CSRFTOKEN': 'stale-ignored'})
        self.env.start()
        self.addCleanup(self.env.stop)
        for key in ('MIN_REQUEST_INTERVAL', 'JITTER_RANGE'):
            p = patch.object(ig, key, 0)
            p.start()
            self.addCleanup(p.stop)
        self.http = Mock(side_effect=self.reply)
        self.session = SimpleNamespace(cookies=RequestsCookieJar(), headers={}, request=self.http, close=Mock())
        self.factory_patch = patch.object(ig.requests, 'Session', return_value=self.session)
        self.factory = self.factory_patch.start()
        self.addCleanup(self.factory_patch.stop)
        self.addCleanup(lambda: setattr(ig, '_client', None))

    def reply(self, method, url, **kwargs):
        if method == 'GET':
            return response(body=BOOTSTRAP, content_type='text/html')
        operation = kwargs['data']['fb_api_req_friendly_name']
        if operation == 'PolarisPostRootQuery':
            data = {'xdt_api__v1__media__shortcode__web_info': {'items': [self.item]}}
        else:
            data = self.pages.pop(0) if self.pages else profile_data([self.profile_item])
        return response(data={'data': data})

    async def test_counts_come_from_exact_feed_reel_and_bootstrap_is_reused(self):
        stats = await ig.get_instagram_stats(URL)
        self.assertEqual((stats['views'], stats['views_raw'], stats['reactions'], stats['comments']),
                         (107526, 107526, '2.3K', '66'))
        self.assertEqual(stats['er'], 2.24)
        self.assertEqual(self.http.call_count, 3)
        for call in self.http.call_args_list:
            self.assertFalse(call.kwargs['allow_redirects'])
            if call.args[0] == 'POST':
                self.assertEqual(call.args[1], 'https://www.instagram.com/api/graphql')
                self.assertEqual(call.kwargs['headers']['x-csrftoken'], 'test-csrf')
        params = json.loads(self.http.call_args.kwargs['data']['variables'])
        self.assertEqual(params['user_id'], '123')
        self.assertEqual(params['data']['target_user_id'], '123')
        await ig.get_instagram_stats(URL.replace('/reel/', '/reels/'))
        self.assertEqual(self.http.call_count, 5)
        self.factory.assert_called_once()

    async def test_pagination_matches_second_page_and_sends_cursor(self):
        self.pages = [profile_data([{**PROFILE_ITEM, 'code': 'another'}], 'next-page'),
                      profile_data([PROFILE_ITEM])]
        result = await ig.get_instagram_stats(URL)
        self.assertEqual(result['views_raw'], 107526)
        self.assertEqual(self.http.call_count, 4)
        params = json.loads(self.http.call_args.kwargs['data']['variables'])
        self.assertEqual(params['after'], 'next-page')
        self.assertEqual(params['first'], ig.PROFILE_PAGE_SIZE)
        self.assertIsNone(params['before'])
        self.assertIsNone(params['last'])
        self.assertNotIn('max_id', params['data'])

    async def test_repeated_cursor_does_not_loop_or_return_another_reel(self):
        self.pages = [profile_data([{**PROFILE_ITEM, 'code': 'another'}], 'same')] * 2
        with self.assertRaisesRegex(ig.InstagramError, 'не найден'):
            await ig.get_instagram_stats(URL)
        self.assertEqual(self.http.call_count, 4)

    async def test_missing_counts_are_unknown_but_zero_is_valid(self):
        for value in (None, '520.7K', True, -1):
            with self.subTest(value=value):
                self.profile_item = {**PROFILE_ITEM, 'play_count': value}
                with self.assertRaisesRegex(ig.InstagramError, 'просмотров'):
                    await ig.get_instagram_stats(URL)
        self.profile_item = {**PROFILE_ITEM, 'play_count': '0'}
        self.item['like_count'] = None
        stats = await ig.get_instagram_stats(URL)
        self.assertEqual(stats['views_raw'], 0)
        self.assertIsNone(stats['likes_raw'])
        self.assertEqual(stats['reactions'], '—')
        self.assertEqual(stats['er'], '—')

    async def test_wrong_shortcode_is_rejected_before_profile_request(self):
        self.item['code'] = 'another'
        with self.assertRaisesRegex(ig.InstagramError, 'shortcode'):
            await ig.get_instagram_stats(URL)
        self.assertEqual(self.http.call_count, 2)

    async def test_null_profile_is_not_success(self):
        self.pages = [{'fetch__XDTUserDict': {'clips_connection': None}}]
        with self.assertRaisesRegex(ig.InstagramError, 'лента автора'):
            await ig.get_instagram_stats(URL)

    async def test_cookie_replacement_discards_previous_session(self):
        await ig.get_instagram_stats(URL)
        with patch.dict(os.environ, {'INSTAGRAM_COOKIE': 'sessionid=new-session; csrftoken=new-csrf; ds_user_id=456'}):
            await ig.get_instagram_stats(URL)
        self.assertEqual(self.factory.call_count, 2)
        self.session.close.assert_called_once()
        self.assertEqual(self.http.call_args.kwargs['headers']['x-csrftoken'], 'new-csrf')

    async def test_refresh_keeps_rotated_cookies_and_replaces_page_tokens(self):
        await ig.get_instagram_stats(URL)
        ig._client.tokens_at -= ig.TOKEN_REFRESH_INTERVAL + 1
        self.session.cookies.set('csrftoken', 'rotated', domain='.instagram.com', path='/')
        self.session.cookies.set('sessionid', 'rotated-session', domain='.instagram.com', path='/')
        self.http.side_effect = [
            response(body=BOOTSTRAP.replace('test-dtsg', 'refreshed')),
            response(data={'data': {'xdt_api__v1__media__shortcode__web_info': {'items': [self.item]}}}),
            response(data={'data': profile_data([self.profile_item])}),
        ]
        result = await ig.get_instagram_stats(URL)
        self.assertEqual(result['views_raw'], 107526)
        self.factory.assert_called_once()
        self.session.close.assert_not_called()
        self.assertEqual(self.session.cookies.get_dict()['sessionid'], 'rotated-session')
        self.assertEqual(self.http.call_args.kwargs['headers']['x-csrftoken'], 'rotated')
        self.assertEqual(self.http.call_args.kwargs['data']['fb_dtsg'], 'refreshed')

    async def test_home_redirect_uses_fixed_url_then_original_shortcode_and_profile(self):
        def replies(method, url, **kwargs):
            if self.http.call_count == 1:
                r = response(302, content_type='text/html')
                r.headers['location'] = 'https://www.instagram.com/?next=private-secret'
                return r
            return self.reply(method, url, **kwargs)
        self.http.side_effect = replies
        stats = await ig.get_instagram_stats(URL)
        self.assertEqual(stats['views_raw'], 107526)
        self.assertEqual([x.args[0] for x in self.http.call_args_list], ['GET', 'GET', 'POST', 'POST'])
        self.assertEqual(self.http.call_args_list[1].args[1], 'https://www.instagram.com/')
        self.assertNotIn('private-secret', str(self.http.call_args_list))
        self.assertTrue(all(not c.kwargs['allow_redirects'] for c in self.http.call_args_list))
        self.assertEqual(json.loads(self.http.call_args_list[2].kwargs['data']['variables']),
                         {'shortcode': ITEM['code']})

    async def test_bootstrap_does_not_follow_login_challenge_external_or_loop(self):
        for location, count in (('/accounts/login/', 1), ('/challenge/', 1), ('/checkpoint/', 1),
                                ('https://other.example/', 1), ('/', 2)):
            with self.subTest(location=location):
                r = response(302, content_type='text/html')
                r.headers['location'] = location
                self.http.reset_mock()
                self.http.side_effect = [r, r]
                with self.assertLogs(ig.logger, level='WARNING'), self.assertRaises(ig.InstagramError):
                    await ig.get_instagram_stats(URL)
                self.assertEqual(self.http.call_count, count)
                self.assertIsNone(ig._client)

    async def test_session_cleared_on_redirect_is_not_replayed(self):
        def revoked(*args, **kwargs):
            self.session.cookies.clear()
            r = response(302, content_type='text/html')
            r.headers['location'] = '/'
            return r
        self.http.side_effect = revoked
        with self.assertLogs(ig.logger, level='WARNING'), self.assertRaisesRegex(ig.InstagramError, 'Обнови cookies'):
            await ig.get_instagram_stats(URL)
        self.http.assert_called_once()

    async def test_home_without_tokens_never_queries_graphql(self):
        r = response(302, content_type='text/html')
        r.headers['location'] = '/'
        self.http.side_effect = [r, response(body='<html>login</html>')]
        with self.assertLogs(ig.logger, level='WARNING') as logs, self.assertRaisesRegex(ig.InstagramError, 'Повтори запрос позже'):
            await ig.get_instagram_stats(URL)
        self.assertIn('stage=session_home', ' '.join(logs.output))
        self.assertEqual(self.http.call_count, 2)
        self.assertIsNone(ig._client)

    def test_only_confirmed_login_failures_ask_for_cookies(self):
        for data in ({'message': 'login_required'}, {'require_login': True, 'data': {}},
                     {'error_type': 'login_required'}, {'error': 'login_required'},
                     {'errors': [{'extensions': {'code': 'LOGIN_REQUIRED'}}]}):
            with self.subTest(data=data), self.assertLogs(ig.logger, level='WARNING'):
                with self.assertRaisesRegex(ig.InstagramError, 'Обнови cookies'):
                    ig._read_response(response(data=data), 'profile')

    async def test_session_json_error_uses_signal_even_when_http_ok(self):
        for signal, expected in [('login_required', 'Обнови cookies'), ('challenge_required', 'проверку')]:
            self.http.side_effect = [response(data={'message': signal}, content_type='application/json; charset=utf-8')]
            with self.subTest(signal=signal), self.assertLogs(ig.logger, level='WARNING'):
                with self.assertRaisesRegex(ig.InstagramError, expected):
                    await ig.get_instagram_stats(URL)
                self.assertIsNone(ig._client)

    def test_limit_challenge_and_unknown_are_not_expired_sessions(self):
        cases = [
            (429, {'require_login': True}, 'ограничил'),
            (400, {'message': 'feedback_required'}, 'ограничил'),
            (200, {'message': 'Please wait a few minutes before you try again.'}, 'ограничил'),
            (403, {'checkpoint_required': True, 'require_login': True}, 'проверку'),
            (200, {'message': 'challenge_required'}, 'проверку'),
            (200, {'errors': [{'message': 'private-secret'}]}, 'статистику'),
            (401, {}, 'Проверь вход'), (403, {}, 'Проверь вход'), (503, {}, 'статистику'),
        ]
        for code, data, expected in cases:
            with self.subTest(code=code, data=data), self.assertLogs(ig.logger, level='WARNING') as logs:
                with self.assertRaisesRegex(ig.InstagramError, expected) as error:
                    ig._read_response(response(code, data=data), 'shortcode')
                self.assertNotIn('cookies', str(error.exception))
                self.assertNotIn('private-secret', str(error.exception) + ' '.join(logs.output))

    async def test_reply_shows_login_hint_only_on_login_redirect(self):
        bot = bot_functions()
        bot['track_check'] = AsyncMock()
        for path, expected in (('/accounts/login/', 'Обнови cookies'), ('/challenge/', 'проверку'),
                               ('/checkpoint/', 'проверку'), ('/', 'Повтори запрос позже')):
            r = response(302, content_type='text/html')
            r.headers['location'] = path + '?next=private-secret'
            self.http.side_effect = [r, r]
            with self.subTest(path=path), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                with self.assertLogs(ig.logger, level='WARNING') as logs:
                    text, _, _ = await bot['build_message']([URL])
                self.assertIn(expected, text)
                self.assertEqual('Обнови cookies' in text, path == '/accounts/login/')
                self.assertNotIn('private-secret', text + ' '.join(logs.output))

    async def test_missing_cookie_never_starts_http(self):
        with patch.dict(os.environ, {'INSTAGRAM_COOKIE': ''}):
            with self.assertRaisesRegex(ig.InstagramError, 'INSTAGRAM_COOKIE'):
                await ig.get_instagram_stats(URL)
        self.http.assert_not_called()

    async def test_network_error_does_not_reveal_exception_or_retry(self):
        self.http.side_effect = RequestException('private-secret')
        with self.assertLogs(ig.logger, level='WARNING'):
            try:
                await ig.get_instagram_stats(URL)
            except ig.InstagramError as error:
                self.assertNotIn('private-secret', ''.join(traceback.format_exception(error)))
            else:
                self.fail('Expected InstagramError')
        self.http.assert_called_once()

    def test_graphql_failure_and_html_are_safely_reported_even_with_http_200(self):
        for code, body, content_type in (
            (200, json.dumps({'data': None, 'errors': [{'message': 'private-secret'}]}), 'text/javascript'),
            (200, 'for (;;);' + json.dumps({'error': 1357054, 'errorDescription': 'private-secret'}), 'application/x-javascript'),
            (200, json.dumps({'status': 'fail', 'message': 'private-secret'}), 'application/json'),
            (401, 'private-secret', 'text/html'), (429, 'private-secret', 'text/plain'),
            (200, 'private-secret', 'text/html'),
        ):
            with self.subTest(code=code, content_type=content_type):
                with self.assertLogs(ig.logger, level='WARNING') as logs:
                    with self.assertRaises(ig.InstagramError) as error:
                        ig._read_response(response(code, body=body, content_type=content_type), 'profile')
                output = str(error.exception) + ' '.join(logs.output)
                self.assertIn('stage=profile', output)
                self.assertNotIn('private-secret', output)

    def test_xssi_json_and_legacy_feed_shape_remain_supported(self):
        data = ig._read_response(response(body='for (;;);' + json.dumps({'data': {'ok': True}})), 'shortcode')
        self.assertEqual(data, {'ok': True})
        conn = {'edges': []}
        self.assertIs(ig._profile_connection({'xdt_api__v1__clips__user__connection_v2': conn}), conn)

    def test_redirect_destination_is_classified_without_secrets(self):
        for location, target in (
            ('https://www.instagram.com/accounts/login/?next=private-secret#private-secret', 'instagram_login'),
            ('/challenge/private-secret/?token=private-secret', 'instagram_challenge'),
            ('https://i.instagram.com/checkpoint/private-secret/', 'instagram_checkpoint'),
            ('https://www.instagram.com/?token=private-secret', 'instagram_home'),
            ('https://other.example/accounts/login/?token=private-secret', 'external'),
            ('/private-secret', 'other'), ('https://[invalid', 'invalid'),
        ):
            r = response(302, body='private-secret', content_type='text/html')
            r.headers['location'] = location
            with self.assertLogs(ig.logger, level='WARNING') as logs:
                with self.assertRaises(ig.InstagramError) as error:
                    ig._read_response(r, 'shortcode')
            output = str(error.exception) + ' '.join(logs.output)
            self.assertIn(f'"redirect_target": "{target}"', ' '.join(logs.output))
            self.assertNotIn('private-secret', output)


    async def test_mixed_batch_copy_order_totals_and_cpv(self):
        bot = bot_functions()
        def stats(platform, views):
            return {"platform": platform, "channel": "example", "title": "Example", "views": views,
                    "views_raw": views, "reactions": "1K", "comments": "1", "shares": "—",
                    "er": 1, "url": "https://example.com"}
        bot.update(get_telegram_stats=AsyncMock(return_value=stats("Telegram", 379800)),
                   get_youtube_stats=AsyncMock(return_value=stats("YouTube", 520700)),
                   get_tiktok_stats=lambda url: stats("TikTok", 30), track_check=AsyncMock())
        urls = ["https://t.me/example/123", URL, "https://youtu.be/example", "https://tiktok.com/@example/video/123"]
        text, total, _ = await bot["build_message"](urls, budget=10000)
        self.assertEqual(total, 1008056)
        self.assertIn("<pre>379800\n107526\n520700\n30</pre>", text)
        self.assertIn("<b>CPV:</b> 0.01 ₽", text)
        self.profile_item = {**PROFILE_ITEM, "play_count": None}
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            text, total, _ = await bot["build_message"](urls)
        self.assertEqual(total, 900530)
        self.assertIn("<pre>379800\nN/A\n520700\n30</pre>", text)

    async def test_new_links_cancel_pending_budget_and_keep_refresh(self):
        bot = bot_functions()
        keyboard = bot["build_refresh_keyboard"]()
        reply = AsyncMock(return_value=SimpleNamespace(message_id=11))
        update = SimpleNamespace(effective_user=SimpleNamespace(id=1), effective_chat=SimpleNamespace(id=2),
                                 message=SimpleNamespace(text=URL, message_id=10, reply_text=reply))
        bot.update(pending_title={}, pending_budget={1: {"message_id": 9}}, pending_cbudget={},
                   pending_update={}, pending_broadcast={}, log_message=AsyncMock(), track_user=AsyncMock(),
                   build_message=AsyncMock(return_value=("card", 107526, {})), save_message_data=AsyncMock(),
                   REFRESH_KEYBOARD=keyboard, apply_budget=AsyncMock())
        await bot["handle_message"](update, SimpleNamespace())
        bot["apply_budget"].assert_not_called()
        bot["build_message"].assert_awaited_once_with([URL])
        self.assertNotIn(1, bot["pending_budget"])
        self.assertEqual(reply.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data, "refresh")

    async def test_refresh_reuses_urls_and_budget(self):
        bot = bot_functions()
        entry = {"urls": [URL], "snapshots": {}, "budget": 10000, "title": None, "cbudgets": None}
        bot.update(load_message_data=AsyncMock(return_value=entry), save_message_data=AsyncMock(),
                   build_message=AsyncMock(return_value=("updated", 107526, {})))
        query = SimpleNamespace(message=SimpleNamespace(message_id=11), answer=AsyncMock(), edit_message_text=AsyncMock())
        await bot["handle_refresh"](SimpleNamespace(callback_query=query), SimpleNamespace())
        bot["build_message"].assert_awaited_once_with([URL], {}, has_title=False, budget=10000, cbudgets=None)
        self.assertEqual(query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data, "refresh")

def bot_functions():
    # bot.py starts polling on import. Load only its unchanged function definitions.
    path = Path(__file__).with_name("bot.py")
    tree = ast.parse(path.read_text())
    tree.body = [ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)] + [
        node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    namespace = {
        "asyncio": asyncio, "re": re, "html": html, "traceback": traceback,
        "datetime": datetime, "ZoneInfo": ZoneInfo, "urlparse": urlparse,
        "InlineKeyboardButton": InlineKeyboardButton, "InlineKeyboardMarkup": InlineKeyboardMarkup,
        "RAW_FIELDS": {"views": ("views_raw", "views"), "reactions": ("likes_raw", None),
                       "comments": ("comments_raw", None), "shares": ("shares_raw", None)},
        "get_instagram_stats": ig.get_instagram_stats,
    }
    exec(compile(ast.fix_missing_locations(tree), str(path), "exec"), namespace)
    return namespace

if __name__ == "__main__":
    unittest.main()
