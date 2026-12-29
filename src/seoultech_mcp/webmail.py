"""Read-only adapter for the current SeoulTech Mailplug webmail UI."""

from __future__ import annotations

import hashlib
import http.cookiejar
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from typing import Any


from .mail import MAX_SEARCH_RESULTS, MailError, SEOUL, _HTMLText, check_range, settings


BASE = "https://mail.seoultech.ac.kr"
PAGE_SIZE = 100
SESSION_TTL = int(os.environ.get("SEOULTECH_SESSION_TTL", "1200"))

# Signed-in webmail cookies, memory only, keyed by (email, password hash) so a wrong
# password never reuses someone's session. Lost on restart by design.
_sessions: dict[tuple[str, str], tuple[str, float]] = {}
_sessions_lock = threading.Lock()


def _session_key(email: str, password: str) -> tuple[str, str]:
    return email.lower(), hashlib.sha256(password.encode()).hexdigest()


def forget_sessions(email: str) -> None:
    with _sessions_lock:
        for key in [key for key in _sessions if key[0] == email.lower()]:
            del _sessions[key]


def _address(recipient: Any) -> str:
    if not isinstance(recipient, dict):
        return ""
    name = str(recipient.get("displayName") or "").strip()
    email = str(recipient.get("emailAddress") or "").strip()
    return f"{name} <{email}>" if name and email else name or email


def _received(row: dict[str, Any]) -> datetime:
    raw = row.get("receivedDateTime")
    if not isinstance(raw, str):
        raise MailError("웹메일 응답에 수신 시각이 없습니다.")
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise MailError("웹메일 수신 시각을 해석할 수 없습니다.") from exc
    if parsed.tzinfo is None:
        raise MailError("웹메일 수신 시각에 시간대가 없습니다.")
    return parsed.astimezone(SEOUL)


def _metadata(row: dict[str, Any]) -> dict[str, Any]:
    identifier = row.get("messageId")
    if not isinstance(identifier, int):
        raise MailError("웹메일 응답에 메일 ID가 없습니다.")
    recipients = row.get("toRecipients")
    to = ", ".join(_address(item) for item in recipients) if isinstance(recipients, list) else _address(row.get("toRecipient"))
    return {
        "uid": identifier,  # Public tool field retained for compatibility; this is a webmail message ID.
        "subject": str(row.get("subject") or ""),
        "sender": _address(row.get("fromRecipient")),
        "to": to,
        "received_at": _received(row).isoformat(),
        "header_date": str(row.get("receivedDateTime") or ""),
        "message_id": "",
        "unread": row.get("messageFlag") == "N",
        "size_bytes": int(row.get("mailSize") or 0),
    }


def _body_text(value: Any) -> str:
    body = str(value or "")
    if not re.search(r"<(?:html|body|div|p|br|span|table|a|style|script)\b", body, re.I):
        return body.strip()
    parser = _HTMLText()
    parser.feed(body)
    return parser.text()


class WebmailClient:
    backend = "webmail"

    def __init__(self, credentials: tuple[str, str] | None = None) -> None:
        self._credentials = credentials

    def __enter__(self) -> WebmailClient:
        self.username, password = self._credentials or settings()
        key = _session_key(self.username, password)
        with _sessions_lock:
            cookie, expires = _sessions.get(key, ("", 0.0))
        if cookie and expires > time.time():
            self._cookie = cookie
            try:
                self._mailbox_id = self._inbox_id()
                return self
            except MailError:
                pass  # Session ended on the server side: sign in again below.
        self._cookie = self._http_login(password)
        try:
            self._mailbox_id = self._inbox_id()
        except MailError:
            with _sessions_lock:
                _sessions.pop(key, None)
            raise
        with _sessions_lock:
            _sessions[key] = (self._cookie, time.time() + SESSION_TTL)
        return self

    def __exit__(self, *_: object) -> None:
        pass

    def _http_login(self, password: str) -> str:
        """Submit the webmail login form over plain HTTPS and return the session Cookie header."""
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        opener.addheaders = [("User-Agent", "seoultech-mail-mcp")]
        try:
            page = opener.open(f"{BASE}/member/login", timeout=30).read().decode("utf-8", "replace")
            form = dict(re.findall(r'<input type="hidden" name="(\w+)"[^>]*value="([^"]*)"', page))
            if "myvalue" not in form:
                raise MailError("웹메일 로그인 화면 형식이 바뀌었습니다.")
            # The page's passport() sends the CSRF cookie as mailplug_token.
            csrf = next((cookie.value for cookie in jar if cookie.name == "csrf_mailplug_token"), form.get("mailplug_token", ""))
            form.update(mailplug_token=csrf, language_select="kr", cid=self.username.split("@")[0], cpw=password)
            opener.open(f"{BASE}/member/do_login", urllib.parse.urlencode(form).encode(), timeout=30).read()
            if not any(cookie.name == "MP_AUT" for cookie in jar):
                raise MailError("웹메일 로그인에 실패했습니다. 아이디와 비밀번호를 확인하세요.")
            # Login only sets the session; the API needs the access token minted by this refresh.
            refresh = urllib.request.Request(
                f"{BASE}/api/v2/member/auth/token/refresh", b'{"force":true}', {"Content-Type": "application/json"}
            )
            opener.open(refresh, timeout=30).read()
        except (urllib.error.URLError, TimeoutError) as exc:
            raise MailError("웹메일 로그인 요청에 실패했습니다. 네트워크와 학교 메일 서비스 상태를 확인하세요.") from exc
        return "; ".join(f"{cookie.name}={cookie.value}" for cookie in jar)

    def _inbox_id(self) -> int:
        mailboxes = self._get_json("/api/v2/mail/mailboxes?mailStats=false&limit=0")
        inbox = next((item for item in mailboxes.get("value", []) if item.get("type") == 2), None)
        if inbox is None or not isinstance(inbox.get("mailboxId"), int):
            raise MailError("웹메일에서 받은편지함 ID를 찾지 못했습니다.")
        return inbox["mailboxId"]

    def _get_json(self, path: str) -> dict[str, Any]:
        request = urllib.request.Request(
            BASE + path, headers={"Cookie": self._cookie, "Accept": "application/json", "User-Agent": "seoultech-mail-mcp"}
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                body = response.read()
        except urllib.error.HTTPError as exc:
            raise MailError(f"웹메일 조회가 거부되었습니다 (HTTP {exc.code}). 다시 로그인하거나 학교 메일 서비스 상태를 확인하세요.") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise MailError("웹메일 조회 요청에 실패했습니다.") from exc
        try:
            data = json.loads(body)
        except ValueError as exc:
            raise MailError("웹메일 응답이 JSON 형식이 아닙니다.") from exc
        if not isinstance(data, dict):
            raise MailError("웹메일 응답 형식이 바뀌었습니다.")
        return data

    def _page(self, offset: int, query: str = "") -> tuple[list[dict[str, Any]], int]:
        """One page of the inbox, newest first, and the total number of matching messages."""
        path = f"/api/v2/mail/mailboxes/{self._mailbox_id}/messages?limit={PAGE_SIZE}&offset={offset}"
        data = self._get_json(path + (f"&search={urllib.parse.quote(query)}" if query else ""))
        rows = data.get("value")
        if not isinstance(rows, list):
            raise MailError("웹메일 목록 응답 형식이 바뀌었습니다.")
        return rows, int(data.get("total") or 0)

    def _between(self, day: date, end: date) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        offset = 0
        while offset < MAX_SEARCH_RESULTS:
            rows, total = self._page(offset)
            if not rows:
                break
            messages += [_metadata(row) for row in rows if day <= _received(row).date() <= end]
            offset += len(rows)
            # The inbox API returns newest first; a page older than the target day completes the search.
            if _received(rows[-1]).date() < day or offset >= total:
                break
        if offset >= MAX_SEARCH_RESULTS and rows and _received(rows[-1]).date() >= day:
            raise MailError(f"검색 결과가 {MAX_SEARCH_RESULTS}건을 넘습니다. 조회 한도를 늘려야 합니다.")
        return messages

    def list_messages(self, day: date, limit: int = 100, unread_only: bool = False, end: date | None = None) -> dict[str, Any]:
        if not 1 <= limit <= 500:
            raise MailError("limit은 1~500 사이여야 합니다.")
        end = check_range(day, end)
        messages = [message for message in self._between(day, end) if message["unread"] or not unread_only]
        messages.sort(key=lambda item: (item["received_at"], item["uid"]), reverse=True)
        return {
            "date": day.isoformat(),
            "end_date": end.isoformat(),
            "timezone": "Asia/Seoul",
            "backend": self.backend,
            "total": len(messages),
            "unread": sum(message["unread"] for message in messages),
            "truncated": len(messages) > limit,
            "messages": messages[:limit],
        }

    def _detail(self, uid: int) -> dict[str, Any]:
        """Metadata plus the full body text."""
        data = self._get_json(f"/api/v2/mail/mailboxes/{self._mailbox_id}/messages/{uid}")
        if data.get("messageId") != uid:
            raise MailError("웹메일이 다른 메일 ID를 반환했습니다.")
        return {**_metadata(data), "body": _body_text(data.get("body") or data.get("mailPreview"))}

    def get_message(self, uid: int, max_chars: int = 12_000) -> dict[str, Any]:
        if uid < 1:
            raise MailError("메일 ID는 양의 정수여야 합니다.")
        if not 500 <= max_chars <= 50_000:
            raise MailError("max_chars는 500~50000 사이여야 합니다.")
        detail = self._detail(uid)
        body = detail["body"]
        return {
            **detail,
            "body": body[:max_chars],
            "body_truncated": len(body) > max_chars,
            "attachment_content_included": False,
        }

    def daily_digest(self, day: date, limit: int = 100, preview_chars: int = 500, end: date | None = None) -> dict[str, Any]:
        listing = self.list_messages(day, limit=limit, end=end)
        self._add_previews(listing["messages"], preview_chars)
        return listing

    def _search(self, query: str, limit: int) -> tuple[list[dict[str, Any]], int]:
        """Newest `limit` matches and the total number of matches."""
        messages: list[dict[str, Any]] = []
        total = 0
        while len(messages) < limit:
            rows, total = self._page(len(messages), query)
            messages += [_metadata(row) for row in rows]
            if not rows or len(messages) >= total:
                break
        return messages[:limit], total

    def search_messages(self, query: str, limit: int = 50, preview_chars: int = 300) -> dict[str, Any]:
        """Full-text search (subject, sender, body) over the whole inbox, newest first."""
        query = query.strip()
        if not query:
            raise MailError("검색어를 입력하세요.")
        if not 1 <= limit <= 200:
            raise MailError("limit은 1~200 사이여야 합니다.")
        messages, total = self._search(query, limit)
        self._add_previews(messages, preview_chars)
        return {"query": query, "timezone": "Asia/Seoul", "total": total, "truncated": total > len(messages), "messages": messages}

    def _add_previews(self, messages: list[dict[str, Any]], preview_chars: int) -> None:
        if not 50 <= preview_chars <= 2_000:
            raise MailError("preview_chars는 50~2000 사이여야 합니다.")

        def add_preview(message: dict[str, Any]) -> None:
            try:
                detail = self.get_message(message["uid"], max_chars=max(500, preview_chars))
                message["preview"] = detail["body"][:preview_chars]
                message["preview_truncated"] = detail["body_truncated"] or len(detail["body"]) > preview_chars
            except MailError as exc:
                message["preview"] = ""
                message["preview_error"] = str(exc)

        # Bodies are independent HTTP reads with the same cookie; fetch them side by side.
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(add_preview, messages))
