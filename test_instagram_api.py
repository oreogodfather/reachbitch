"""Offline regression checks. No polling, browser cookies, Redis or live requests."""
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
from unittest.mock import AsyncMock, patch
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

import instagram_api as ig


URL = "https://www.instagram.com/reel/DeKGnBvqrev/?stkn=test"
ITEM = {
    "code": "DeKGnBvqrev", "play_count": 107526, "like_count": 2342,
    "comment_count": 66, "user": {"pk": 123, "username": "example"},
    "caption": {"text": "Example reel"},
}


def response(status=200, data=None, body=None, content_type="application/json"):
    result = requests.Response()
    result.status_code = status
    result.headers["content-type"] = content_type
    result._content = (body if body is not None else json.dumps(data)).encode()
    return result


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


class InstagramChecks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"INSTAGRAM_COOKIE": "sessionid=test-only", "INSTAGRAM_CSRFTOKEN": "test-only"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.http = patch.object(ig.requests, "get", return_value=response(data={"status": "ok", "items": [ITEM]}))
        self.get = self.http.start()
        self.addCleanup(self.http.stop)
        self.throttle = patch.object(ig, "_throttle", new_callable=AsyncMock)
        self.throttle.start()
        self.addCleanup(self.throttle.stop)

    async def test_exact_reel_full_counts_and_one_request(self):
        stats = await ig.get_instagram_stats(URL)
        self.assertEqual((stats["views"], stats["views_raw"], stats["reactions"], stats["comments"]),
                         (107526, 107526, "2.3K", "66"))
        self.assertEqual(stats["er"], 2.24)
        self.get.assert_called_once()
        self.assertEqual(self.get.call_args.args[0], "https://i.instagram.com/api/v1/media/4002040289084225455/info/")
        self.assertFalse(self.get.call_args.kwargs["allow_redirects"])

    async def test_denials_and_html_are_safe_and_not_retried(self):
        for status, content_type, body in (
            (401, "application/json", json.dumps({"status": "fail", "require_login": True, "message": "private-secret"})),
            (403, "application/json", json.dumps({"status": "fail", "message": "challenge_required"})),
            (429, "text/html", "private-secret"),
            (302, "text/html", "private-secret"),
            (200, "text/html", "private-secret"),
            (200, "application/json", json.dumps({"status": "fail", "error": 1357054})),
        ):
            with self.subTest(status=status, content_type=content_type):
                self.get.reset_mock()
                self.get.return_value = response(status=status, body=body, content_type=content_type)
                with self.assertLogs(ig.logger, level="WARNING") as logs:
                    with self.assertRaises(ig.InstagramError) as error:
                        await ig.get_instagram_stats(URL)
                output = str(error.exception) + " ".join(logs.output)
                self.assertIn("stage=media_info", output)
                self.assertIn(f"http_status={status}", output)
                self.assertNotIn("private-secret", output)
                self.assertNotIn("test-only", output)
                self.get.assert_called_once()

    async def test_missing_views_are_not_zero_and_wrong_reel_is_rejected(self):
        for item in ({**ITEM, "play_count": None}, {**ITEM, "play_count": "520.7K"}, {**ITEM, "code": "another"}):
            with self.subTest(item=item):
                self.get.return_value = response(data={"status": "ok", "items": [item]})
                with self.assertRaises(ig.InstagramError):
                    await ig.get_instagram_stats(URL)

    async def test_zero_is_valid_and_missing_likes_remain_unknown(self):
        self.get.return_value = response(data={"status": "ok", "items": [{**ITEM, "play_count": "0", "like_count": None}]})
        stats = await ig.get_instagram_stats(URL)
        self.assertEqual(stats["views_raw"], 0)
        self.assertEqual(stats["reactions"], "—")
        self.assertIsNone(stats["likes_raw"])
        self.assertEqual(stats["er"], "—")

    async def test_network_error_does_not_reveal_exception_content(self):
        self.get.side_effect = requests.ConnectionError("private-secret")
        with self.assertLogs(ig.logger, level="WARNING"):
            try:
                await ig.get_instagram_stats(URL)
            except ig.InstagramError as error:
                self.assertNotIn("private-secret", "".join(traceback.format_exception(error)))
            else:
                self.fail("Expected a safe InstagramError")

    async def test_missing_configuration_does_not_make_request(self):
        with patch.dict(os.environ, {"INSTAGRAM_COOKIE": "", "INSTAGRAM_CSRFTOKEN": ""}):
            with self.assertRaisesRegex(ig.InstagramError, "INSTAGRAM_COOKIE"):
                await ig.get_instagram_stats(URL)
        self.get.assert_not_called()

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
        self.get.return_value = response(data={"status": "ok", "items": [{**ITEM, "play_count": None}]})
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


if __name__ == "__main__":
    unittest.main()
