"""Local-only SQLite copy of the inbox, so repeated reads and searches skip the webmail server.

Used by the stdio server for the one configured account, never for OAuth users.
Mail bodies do not change, so each is downloaded once; every list or search first
asks the server for the newest page to pick up new mail and read states.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date
from functools import cached_property
from pathlib import Path
from typing import Any

from .mail import MailError, settings
from .webmail import PAGE_SIZE, WebmailClient, _metadata

DEFAULT_PATH = "~/.local/share/seoultech-mcp/mail-cache.db"
# The newest page cannot show read-state changes on older mail; relist everything this often.
FULL_SYNC_SECONDS = 600
# ponytail: bigger inboxes list and search on the server; raise it if relisting stays fast enough.
MAX_CACHED_MESSAGES = 5_000
# With more bodies missing than this, search on the server and download them in the background.
MAX_INLINE_BODIES = 50
_WORKERS = 8
_filling = threading.Lock()


def cache_path() -> Path | None:
    """None when the user turned the cache off."""
    value = os.environ.get("SEOULTECH_MAIL_CACHE", "").strip()
    return None if value.lower() == "off" else Path(value or DEFAULT_PATH).expanduser()


def clear_cache() -> Path | None:
    """Delete the cache file and return its path, or None if there was none."""
    path = cache_path() or Path(DEFAULT_PATH).expanduser()
    existed = path.exists()
    for name in (path.name, path.name + "-journal"):
        path.with_name(name).unlink(missing_ok=True)
    return path if existed else None


def _word_pattern(word: str) -> re.Pattern[str]:
    # Korean joins particles and compounds, so match anywhere. Latin words match at their start: "AI" is not in "email".
    start = "(?<![A-Za-z0-9])" if re.match("[A-Za-z0-9]", word) else ""
    return re.compile(start + re.escape(word), re.IGNORECASE)


class MailCache:
    def __init__(self, path: Path, account: str) -> None:
        self.path, self.account = path, account
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
        os.chmod(path, 0o600)
        with closing(self._connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS mail (account TEXT, uid INTEGER, received TEXT, unread INTEGER, "
                "subject TEXT, sender TEXT, meta TEXT, body TEXT, PRIMARY KEY (account, uid))"
            )
            db.execute("CREATE TABLE IF NOT EXISTS synced (account TEXT PRIMARY KEY, at REAL)")

    def _connect(self) -> sqlite3.Connection:
        # One connection per operation: safe across threads and across several Claude sessions.
        return sqlite3.connect(self.path, timeout=10)

    def _query(self, sql: str, *values: Any) -> list[tuple]:
        with closing(self._connect()) as db:
            return db.execute(sql, (self.account, *values)).fetchall()

    def _upsert(self, db: sqlite3.Connection, messages: Iterable[dict[str, Any]]) -> None:
        db.executemany(
            "INSERT INTO mail VALUES (?, ?, ?, ?, ?, ?, ?, NULL) ON CONFLICT DO UPDATE SET unread = excluded.unread",
            [
                (self.account, m["uid"], m["received_at"], m["unread"], m["subject"], m["sender"], json.dumps(m))
                for m in messages
            ],
        )

    def update(self, messages: list[dict[str, Any]]) -> None:
        with closing(self._connect()) as db, db:
            self._upsert(db, messages)

    def replace(self, messages: list[dict[str, Any]]) -> None:
        """Make the cached list equal to a full server list, keeping bodies already downloaded."""
        with closing(self._connect()) as db, db:
            self._upsert(db, messages)
            keep = {message["uid"] for message in messages}
            cached = db.execute("SELECT uid FROM mail WHERE account = ?", (self.account,)).fetchall()
            db.executemany(
                "DELETE FROM mail WHERE account = ? AND uid = ?", [(self.account, uid) for (uid,) in cached if uid not in keep]
            )
            db.execute("INSERT OR REPLACE INTO synced VALUES (?, ?)", (self.account, time.time()))

    def needs_full_sync(self, total: int) -> bool:
        count = self._query("SELECT count(*) FROM mail WHERE account = ?")[0][0]
        synced = self._query("SELECT at FROM synced WHERE account = ?")
        return count != total or not synced or not 0 <= time.time() - synced[0][0] < FULL_SYNC_SECONDS

    def put_body(self, detail: dict[str, Any]) -> None:
        meta = {key: value for key, value in detail.items() if key != "body"}
        with closing(self._connect()) as db, db:
            self._upsert(db, [meta])
            # The detail response also lists every recipient, unlike the inbox list.
            db.execute(
                "UPDATE mail SET meta = ?, body = ? WHERE account = ? AND uid = ?",
                (json.dumps(meta), detail["body"], self.account, meta["uid"]),
            )

    def detail(self, uid: int) -> dict[str, Any] | None:
        rows = self._query("SELECT meta, unread, body FROM mail WHERE account = ? AND uid = ? AND body IS NOT NULL", uid)
        return {**json.loads(rows[0][0]), "unread": bool(rows[0][1]), "body": rows[0][2]} if rows else None

    def between(self, day: date, end: date) -> list[dict[str, Any]]:
        rows = self._query(
            "SELECT meta, unread FROM mail WHERE account = ? AND substr(received, 1, 10) BETWEEN ? AND ?",
            day.isoformat(), end.isoformat(),
        )
        return [{**json.loads(meta), "unread": bool(unread)} for meta, unread in rows]

    def without_body(self) -> list[int]:
        return [uid for (uid,) in self._query("SELECT uid FROM mail WHERE account = ? AND body IS NULL ORDER BY received DESC")]

    def search(self, query: str) -> list[dict[str, Any]]:
        """Like the webmail search: every word must appear, in any order, in subject, sender or body."""
        patterns = [_word_pattern(word) for word in query.split()]
        rows = self._query(
            "SELECT meta, unread, subject, sender, body FROM mail WHERE account = ? ORDER BY received DESC, uid DESC"
        )
        return [
            {**json.loads(meta), "unread": bool(unread)}
            for meta, unread, *texts in rows
            if all(any(pattern.search(text or "") for text in texts) for pattern in patterns)
        ]


class CachedWebmailClient(WebmailClient):
    def __init__(self, path: Path) -> None:
        super().__init__()
        self._path = path

    def __enter__(self) -> CachedWebmailClient:
        # The later login must use the account this cache was opened for, even if the settings change in between.
        self._credentials = settings()
        self.username = self._credentials[0]
        self._cache = MailCache(self._path, self.username)
        return self

    @cached_property
    def _mailbox_id(self) -> int:
        # Every server path contains the mailbox ID, so the login happens on first server use only.
        super().__enter__()
        return self.__dict__["_mailbox_id"]

    def _sync(self) -> bool:
        """Bring the cached list up to date. False: the inbox is too big to cache."""
        rows, total = self._page(0)
        if total > MAX_CACHED_MESSAGES:
            return False
        self._cache.update([_metadata(row) for row in rows])
        if self._cache.needs_full_sync(total):
            with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
                pages = list(pool.map(self._page, range(PAGE_SIZE, total, PAGE_SIZE)))
            self._cache.replace([_metadata(row) for page in [rows, *(page for page, _ in pages)] for row in page])
        return True

    def _detail(self, uid: int) -> dict[str, Any]:
        detail = self._cache.detail(uid)
        if detail is None:
            detail = super()._detail(uid)
            try:
                self._cache.put_body(detail)
            except sqlite3.Error as exc:
                logging.warning("could not cache a mail body: %s", exc)
        return detail

    def _between(self, day: date, end: date) -> list[dict[str, Any]]:
        return self._cache.between(day, end) if self._sync() else super()._between(day, end)

    def _search(self, query: str, limit: int) -> tuple[list[dict[str, Any]], int]:
        if not self._sync():
            return super()._search(query, limit)
        missing = self._cache.without_body()
        if len(missing) > MAX_INLINE_BODIES:
            if _filling.acquire(blocking=False):
                threading.Thread(target=self._fill, args=(missing,), name="mail-cache-fill", daemon=True).start()
            return super()._search(query, limit)
        if self._download(missing) < len(missing):
            return super()._search(query, limit)  # A missing body could hide a match.
        found = self._cache.search(query)
        return found[:limit], len(found)

    def _download(self, uids: list[int]) -> int:
        def fetch(uid: int) -> bool:
            try:
                self._detail(uid)
                return True
            except MailError:
                return False  # Retried on the next search.

        with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
            return sum(pool.map(fetch, uids))

    def _fill(self, uids: list[int]) -> None:
        try:
            for start in range(0, len(uids), MAX_INLINE_BODIES):
                if not self._download(uids[start:start + MAX_INLINE_BODIES]):
                    break  # Signed out or offline: the next search starts again.
        finally:
            _filling.release()
