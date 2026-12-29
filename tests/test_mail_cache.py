import os
import re
import sqlite3
import tempfile
import threading
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from seoultech_mcp import cli, mail_cache, server, webmail
from seoultech_mcp.mail import MailClient, MailError
from seoultech_mcp.webmail import WebmailClient

ME = ("me@seoultech.ac.kr", "pw")


def mail(uid, day, subject="제목", body="본문", flag="N"):
    return {
        "messageId": uid, "subject": subject, "body": body, "messageFlag": flag,
        "receivedDateTime": f"2026-12-{day:02d}T01:00:00Z",
        "fromRecipient": {"displayName": "학사과", "emailAddress": "office@example.com"},
    }


class CacheTestCase(unittest.TestCase):
    """A fake webmail HTTP API; everything above _get_json is the real code."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "data" / "mail-cache.db"
        self.inbox = []
        self.paths = []
        self.broken = set()
        webmail._sessions.clear()

        def get_json(client, path):
            self.paths.append(path)
            url = urlparse(path)
            query = {key: value[0] for key, value in parse_qs(url.query).items()}
            if url.path.endswith("/mailboxes"):
                return {"value": [{"type": 2, "mailboxId": 7}]}
            if found := re.search(r"/messages/(\d+)$", url.path):
                uid = int(found[1])
                if uid in self.broken:
                    raise MailError("broken")
                return next(item for item in self.inbox if item["messageId"] == uid)
            rows = sorted(self.inbox, key=lambda item: item["receivedDateTime"], reverse=True)
            if "search" in query:
                rows = [row for row in rows if query["search"] in row["subject"]]
            start = int(query["offset"])
            page = [{k: v for k, v in row.items() if k not in ("body", "toRecipients")} for row in rows[start:start + int(query["limit"])]]
            return {"value": page, "total": len(rows)}

        environment = {"SEOULTECH_MAIL_CACHE": str(self.path), "SEOULTECH_EMAIL": ME[0], "SEOULTECH_PASSWORD": ME[1]}
        for item in (
            patch.dict(os.environ, environment),
            patch.object(WebmailClient, "_http_login", lambda client, password: "s=1"),
            patch.object(WebmailClient, "_get_json", get_json),
        ):
            item.start()
            self.addCleanup(item.stop)

    def call(self, operation):
        self.paths.clear()
        with MailClient(cache=True) as client:
            return operation(client)

    def body_reads(self):
        return [path for path in self.paths if re.search(r"/messages/\d+$", path)]

    def list_uids(self, **options):
        listing = self.call(lambda client: client.list_messages(date(2026, 12, 1), end=date(2026, 12, 31), **options))
        return [message["uid"] for message in listing["messages"]]


class CachedReadTests(CacheTestCase):
    def test_second_read_needs_no_request(self):
        self.inbox = [mail(1, 1, body="<p>안녕하세요</p>" + "가" * 600)]
        first = self.call(lambda client: client.get_message(1, 500))
        second = self.call(lambda client: client.get_message(1))
        self.assertEqual(self.paths, [])
        self.assertEqual((len(first["body"]), first["body_truncated"]), (500, True))
        self.assertIn("가" * 600, second["body"])

    def test_read_after_list_keeps_every_recipient(self):
        both = [{"emailAddress": "a@example.com"}, {"emailAddress": "b@example.com"}]
        self.inbox = [{**mail(1, 1), "toRecipient": both[0], "toRecipients": both}]
        self.call(lambda client: client.list_messages(date(2026, 12, 1)))
        for _ in range(2):
            self.assertEqual(self.call(lambda client: client.get_message(1))["to"], "a@example.com, b@example.com")

    def test_failed_cache_write_still_returns_the_body(self):
        self.inbox = [mail(1, 1)]
        with patch.object(mail_cache.MailCache, "put_body", side_effect=sqlite3.OperationalError("disk full")):
            with self.assertLogs(level="WARNING"):
                self.assertEqual(self.call(lambda client: client.get_message(1))["body"], "본문")

    def test_digest_downloads_only_new_bodies(self):
        self.inbox = [mail(1, 1), mail(2, 2)]
        digest = lambda client: client.daily_digest(date(2026, 12, 1), end=date(2026, 12, 31))
        self.call(digest)
        self.inbox.append(mail(3, 3, body="새 본문"))
        result = self.call(digest)
        self.assertEqual([message["uid"] for message in result["messages"]], [3, 2, 1])
        self.assertEqual(result["messages"][0]["preview"], "새 본문")
        self.assertEqual(len(self.body_reads()), 1)

    def test_cached_results_equal_uncached_results(self):
        self.inbox = [mail(1, 1, flag="Y"), mail(2, 2), mail(3, 2)]
        with WebmailClient(ME) as live:
            expected = live.daily_digest(date(2026, 12, 1), limit=2, end=date(2026, 12, 2))
        for _ in range(2):
            self.assertEqual(self.call(lambda c: c.daily_digest(date(2026, 12, 1), limit=2, end=date(2026, 12, 2))), expected)


class SyncTests(CacheTestCase):
    def test_read_state_follows_the_server(self):
        self.inbox = [mail(1, 1), mail(2, 2)]
        self.assertEqual(self.list_uids(unread_only=True), [2, 1])
        self.call(lambda client: client.get_message(1))
        self.inbox[0]["messageFlag"] = "Y"
        self.assertEqual(self.list_uids(unread_only=True), [2])
        self.assertFalse(self.call(lambda client: client.get_message(1))["unread"])

    def test_deleted_mail_disappears_even_beyond_the_first_page(self):
        self.inbox = [mail(uid, 1 + uid % 28) for uid in range(1, 251)]
        oldest = self.list_uids(limit=500)[-1]
        self.inbox = [item for item in self.inbox if item["messageId"] != oldest]
        self.assertNotIn(oldest, self.list_uids(limit=500))
        self.assertEqual(len(self.list_uids(limit=500)), 249)

    def test_unchanged_inbox_needs_one_page(self):
        self.inbox = [mail(uid, 1 + uid % 28) for uid in range(1, 251)]
        self.list_uids()
        self.list_uids()
        self.assertEqual(sum("/messages?" in path for path in self.paths), 1)

    def test_old_read_state_is_refreshed_after_the_full_sync_interval(self):
        self.inbox = [mail(uid, 1 + uid % 28) for uid in range(1, 251)]
        oldest = self.list_uids(limit=500)[-1]
        next(item for item in self.inbox if item["messageId"] == oldest)["messageFlag"] = "Y"
        later = mail_cache.time.time() + mail_cache.FULL_SYNC_SECONDS + 1
        with patch.object(mail_cache.time, "time", return_value=later):
            self.assertNotIn(oldest, self.list_uids(limit=500, unread_only=True))

    def test_inbox_over_the_limit_uses_the_server(self):
        self.inbox = [mail(1, 1), mail(2, 2)]
        with patch.object(mail_cache, "MAX_CACHED_MESSAGES", 1):
            self.assertEqual(self.list_uids(), [2, 1])


class SearchTests(CacheTestCase):
    def search(self, query, limit=50):
        return self.call(lambda client: client.search_messages(query, limit))

    def uids(self, query):
        return [message["uid"] for message in self.search(query)["messages"]]

    def test_words_match_in_any_order_across_subject_sender_and_body(self):
        self.inbox = [mail(1, 1, "심사 안내", "논문을 제출"), mail(2, 2, "논문", "공지"), mail(3, 3, "100% 할인", "IRB_1")]
        self.assertEqual(self.uids("논문 심사"), [1])
        self.assertEqual(self.uids("학사과"), [3, 2, 1])
        self.assertEqual(self.uids("irb"), [3])
        self.assertEqual(self.uids("%"), [3])
        self.assertEqual(self.uids("없는말"), [])
        self.assertEqual(self.body_reads(), [])

    def test_latin_words_match_only_at_a_word_start(self):
        self.inbox = [mail(1, 1, "email 안내"), mail(2, 2, "생성형AI 특강"), mail(3, 3, "AIoT")]
        self.assertEqual(self.uids("ai"), [3, 2])

    def test_limit_keeps_newest_and_reports_total(self):
        self.inbox = [mail(uid, uid) for uid in (1, 2, 3)]
        result = self.search("제목", limit=2)
        self.assertEqual(([m["uid"] for m in result["messages"]], result["total"], result["truncated"]), ([3, 2], 3, True))

    def test_first_search_uses_the_server_and_fills_in_the_background(self):
        self.inbox = [mail(uid, uid) for uid in range(1, 6)]
        with patch.object(mail_cache, "MAX_INLINE_BODIES", 2):
            self.assertEqual(len(self.uids("제목")), 5)
            self.assertTrue(any("search=" in path for path in self.paths))
            for thread in threading.enumerate():
                if thread.name == "mail-cache-fill":
                    thread.join(10)
            self.assertEqual(len(self.uids("제목")), 5)
            self.assertFalse(any("search=" in path for path in self.paths))

    def test_one_unreadable_mail_does_not_break_search(self):
        self.inbox = [mail(1, 1, "공지"), mail(2, 2, "공지")]
        self.broken = {1}
        result = self.search("공지")
        self.assertEqual([message["uid"] for message in result["messages"]], [2, 1])
        self.assertIn("preview_error", result["messages"][1])
        # A missing body could hide a match, so the server has to answer.
        self.assertTrue(any("search=" in path for path in self.paths))


class PrivacyTests(CacheTestCase):
    def test_account_switch_during_a_call_keeps_the_first_account(self):
        self.inbox = [mail(1, 1)]
        with MailClient(cache=True) as client:
            with patch.dict(os.environ, {"SEOULTECH_EMAIL": "other@seoultech.ac.kr"}):
                client.get_message(1)
            self.assertEqual(client.username, ME[0])

    def test_accounts_are_separate(self):
        self.inbox = [mail(1, 1)]
        self.list_uids()
        self.inbox = [mail(2, 2)]
        with patch.dict(os.environ, {"SEOULTECH_EMAIL": "other@seoultech.ac.kr"}):
            self.assertEqual(self.list_uids(), [2])

    @unittest.skipIf(os.name == "nt", "POSIX modes")
    def test_file_is_private(self):
        self.list_uids()
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.parent.stat().st_mode & 0o777, 0o700)

    def test_explicit_credentials_and_off_never_touch_the_disk(self):
        self.inbox = [mail(1, 1)]
        with MailClient(ME, cache=True) as client:
            client.get_message(1)
        with patch.dict(os.environ, {"SEOULTECH_MAIL_CACHE": "off"}):
            self.call(lambda client: client.get_message(1))
        self.assertFalse(self.path.exists())

    def test_clear_cache_command_deletes_the_file(self):
        self.list_uids()
        with patch("sys.argv", ["seoultech-mail", "clear-cache"]), patch("builtins.print"):
            cli.main()
            self.assertFalse(self.path.exists())
            cli.main()  # Nothing to delete is not an error.


class ServerTests(CacheTestCase):
    def run_tool(self, name, arguments):
        import asyncio

        return asyncio.run(server.create_server().call_tool(name, arguments))

    def test_local_tools_use_the_cache_but_connection_check_is_live(self):
        self.inbox = [mail(1, 1)]
        self.run_tool("read_inbox_message", {"uid": 1})
        self.assertTrue(self.path.exists())
        self.paths.clear()
        self.run_tool("read_inbox_message", {"uid": 1})
        self.assertEqual(self.paths, [])
        self.run_tool("check_mail_connection", {})
        self.assertTrue(self.paths)

    def test_broken_cache_file_falls_back_to_the_server(self):
        self.path.parent.mkdir()
        self.path.write_bytes(b"not a database" * 100)
        self.inbox = [mail(1, 1)]
        with self.assertLogs(level="WARNING"):
            result = self.run_tool("read_inbox_message", {"uid": 1})
        self.assertIn("본문", str(result))


if __name__ == "__main__":
    unittest.main()
