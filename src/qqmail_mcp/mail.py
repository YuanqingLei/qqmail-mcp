"""Blocking IMAP/SMTP client for QQ Mail (stdlib only).

Every public method opens its own connection and closes it afterwards. That
is slower than pooling, but it keeps the server stateless and avoids dealing
with QQ dropping idle IMAP connections.
"""

from __future__ import annotations

import base64
import contextlib
import imaplib
import re
import smtplib
import ssl
from dataclasses import dataclass
from datetime import date
from email import message_from_bytes, policy
from email.header import decode_header
from email.message import EmailMessage, Message
from email.utils import formataddr, getaddresses, make_msgid, parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any, Iterator

from .config import MailConfig

HEADER_FIELDS = "FROM TO CC SUBJECT DATE MESSAGE-ID"
FALLBACK_SCAN_LIMIT = 500


class MailError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# IMAP modified UTF-7 (RFC 3501 §5.1.3), used for non-ASCII folder names.
# ---------------------------------------------------------------------------

def _b64_utf16(chunk: str) -> str:
    raw = base64.b64encode(chunk.encode("utf-16-be")).decode("ascii")
    return raw.rstrip("=").replace("/", ",")


def encode_mutf7(name: str) -> str:
    out: list[str] = []
    buf: list[str] = []
    for ch in name:
        if 0x20 <= ord(ch) <= 0x7E:
            if buf:
                out.append("&" + _b64_utf16("".join(buf)) + "-")
                buf = []
            out.append("&-" if ch == "&" else ch)
        else:
            buf.append(ch)
    if buf:
        out.append("&" + _b64_utf16("".join(buf)) + "-")
    return "".join(out)


def decode_mutf7(name: str) -> str:
    def repl(m: re.Match[str]) -> str:
        body = m.group(1)
        if body == "":
            return "&"
        body = body.replace(",", "/")
        body += "=" * (-len(body) % 4)
        return base64.b64decode(body).decode("utf-16-be")

    return re.sub(r"&([A-Za-z0-9+,]*)-", repl, name)


def _quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def imap_folder(name: str) -> str:
    """Folder name as the user sees it -> quoted IMAP mailbox argument."""
    if not name:
        name = "INBOX"
    return _quote(encode_mutf7(name))


# ---------------------------------------------------------------------------
# Decoding helpers
# ---------------------------------------------------------------------------

_CHARSET_ALIASES = {
    "gb2312": "gb18030",
    "gbk": "gb18030",
    "gb_2312-80": "gb18030",
    "x-gbk": "gb18030",
    "cp936": "gb18030",
    "big5": "big5hkscs",
    "unknown-8bit": "utf-8",
    "x-unknown": "utf-8",
}


def _decode_bytes(data: bytes, charset: str | None) -> str:
    candidates = []
    if charset:
        cs = charset.strip().strip('"').lower()
        candidates.append(_CHARSET_ALIASES.get(cs, cs))
    candidates += ["utf-8", "gb18030"]
    for cs in candidates:
        try:
            return data.decode(cs)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", errors="replace")


def decode_header_value(value: Any) -> str:
    if value is None:
        return ""
    value = str(value)
    # compat32 keeps raw 8-bit header bytes as surrogate escapes; recover them.
    try:
        raw8 = value.encode("ascii", errors="surrogateescape")
        if any(b > 0x7F for b in raw8):
            value = _decode_bytes(raw8, None)
    except UnicodeEncodeError:
        pass
    try:
        parts = decode_header(value)
    except Exception:
        return value
    out = []
    for chunk, cs in parts:
        out.append(_decode_bytes(chunk, cs) if isinstance(chunk, bytes) else chunk)
    text = "".join(out)
    return re.sub(r"\s*\r?\n\s*", " ", text).strip()


def _addresses(value: str) -> list[str]:
    result = []
    for name, addr in getaddresses([value]):
        if not addr:
            continue
        result.append(f"{name} <{addr}>" if name else addr)
    return result


def _iso_date(value: str) -> str | None:
    if not value:
        return None
    try:
        return parsedate_to_datetime(value).isoformat()
    except (TypeError, ValueError, IndexError):
        return value


class _HTMLToText(HTMLParser):
    BLOCK = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6", "table", "blockquote"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in {"script", "style", "head", "title"}:
            self._skip += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "head", "title"} and self._skip:
            self._skip -= 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _HTMLToText()
    parser.feed(html)
    parser.close()
    text = "".join(parser.parts).replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n\s*\n+", "\n\n", text)
    return text.strip()


def _part_text(part: Message) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        return ""
    return _decode_bytes(payload, part.get_content_charset())


def _is_attachment(part: Message) -> bool:
    disp = (part.get("Content-Disposition") or "").lower()
    return disp.startswith("attachment") or bool(part.get_filename())


def extract_body(msg: Message) -> tuple[str, str, list[dict[str, Any]]]:
    """Return (text, format, attachments) for a parsed message."""
    plain: list[str] = []
    html: list[str] = []
    attachments: list[dict[str, Any]] = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        if _is_attachment(part):
            payload = part.get_payload(decode=True) or b""
            attachments.append(
                {
                    "filename": decode_header_value(part.get_filename() or ""),
                    "content_type": ctype,
                    "size": len(payload),
                }
            )
        elif ctype == "text/plain":
            plain.append(_part_text(part))
        elif ctype == "text/html":
            html.append(_part_text(part))
    if any(p.strip() for p in plain):
        return "\n\n".join(plain).strip(), "text", attachments
    if html:
        return html_to_text("\n".join(html)), "html-converted", attachments
    return "", "empty", attachments


# ---------------------------------------------------------------------------
# FETCH response parsing
# ---------------------------------------------------------------------------

@dataclass
class _FetchRecord:
    meta: bytes
    payload: bytes


def _iter_fetch(data: list[Any]) -> Iterator[_FetchRecord]:
    current: _FetchRecord | None = None
    for item in data:
        if isinstance(item, tuple):
            if current is not None:
                yield current
            current = _FetchRecord(meta=item[0], payload=item[1])
        elif isinstance(item, bytes) and current is not None:
            # Attributes that the server sent after the literal, e.g. b' FLAGS (\\Seen))'
            current.meta += b" " + item
    if current is not None:
        yield current


def _meta_uid(meta: bytes) -> int | None:
    m = re.search(rb"UID (\d+)", meta)
    return int(m.group(1)) if m else None


def _meta_flags(meta: bytes) -> list[str]:
    m = re.search(rb"FLAGS \(([^)]*)\)", meta)
    return m.group(1).decode("ascii", "replace").split() if m else []


def _meta_size(meta: bytes) -> int | None:
    m = re.search(rb"RFC822\.SIZE (\d+)", meta)
    return int(m.group(1)) if m else None


def _summary(uid: int, meta: bytes, header_bytes: bytes) -> dict[str, Any]:
    msg = message_from_bytes(header_bytes, policy=policy.compat32)
    flags = _meta_flags(meta)
    return {
        "uid": uid,
        "from": decode_header_value(msg.get("From")),
        "to": _addresses(decode_header_value(msg.get("To"))),
        "subject": decode_header_value(msg.get("Subject")),
        "date": _iso_date(decode_header_value(msg.get("Date"))),
        "unread": "\\Seen" not in flags,
        "flagged": "\\Flagged" in flags,
        "size": _meta_size(meta),
    }


# ---------------------------------------------------------------------------
# Search criteria
# ---------------------------------------------------------------------------

def _imap_date(value: str) -> str:
    try:
        d = date.fromisoformat(value)
    except ValueError as exc:
        raise MailError(f"Invalid date {value!r}; use YYYY-MM-DD.") from exc
    return d.strftime("%d-%b-%Y")


@dataclass
class SearchQuery:
    text: str = ""
    from_: str = ""
    to: str = ""
    subject: str = ""
    since: str = ""
    before: str = ""
    unread_only: bool = False

    def base_criteria(self) -> list[str]:
        crit: list[str] = []
        if self.since:
            crit += ["SINCE", _imap_date(self.since)]
        if self.before:
            crit += ["BEFORE", _imap_date(self.before)]
        if self.unread_only:
            crit.append("UNSEEN")
        return crit

    def string_terms(self) -> list[tuple[str, str]]:
        terms = [("TEXT", self.text), ("FROM", self.from_), ("TO", self.to), ("SUBJECT", self.subject)]
        return [(k, v.strip()) for k, v in terms if v and v.strip()]

    def matches_headers(self, summary: dict[str, Any]) -> bool:
        """Client-side approximation used when the server rejects the SEARCH."""

        def has(needle: str, *hay: str) -> bool:
            return needle.lower() in " ".join(hay).lower()

        for key, value in self.string_terms():
            if key == "FROM" and not has(value, summary["from"]):
                return False
            if key == "TO" and not has(value, *summary["to"]):
                return False
            if key == "SUBJECT" and not has(value, summary["subject"]):
                return False
            if key == "TEXT" and not has(value, summary["subject"], summary["from"], *summary["to"]):
                return False
        return True


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

def _check(typ: str, data: Any, what: str) -> Any:
    if typ != "OK":
        detail = b" ".join(d for d in data if isinstance(d, bytes)).decode("utf-8", "replace") if data else ""
        raise MailError(f"IMAP {what} failed: {typ} {detail}".strip())
    return data


class QQMailClient:
    def __init__(self, config: MailConfig):
        self.config = config
        self._ssl = ssl.create_default_context()

    # -- connections -------------------------------------------------------

    @contextlib.contextmanager
    def _imap(self) -> Iterator[imaplib.IMAP4_SSL]:
        try:
            conn = imaplib.IMAP4_SSL(
                self.config.imap_host,
                self.config.imap_port,
                ssl_context=self._ssl,
                timeout=self.config.timeout,
            )
        except OSError as exc:
            raise MailError(f"Cannot connect to {self.config.imap_host}: {exc}") from exc
        try:
            try:
                conn.login(self.config.address, self.config.auth_code)
            except imaplib.IMAP4.error as exc:
                raise MailError(
                    "IMAP login failed. Check QQMAIL_ADDRESS / QQMAIL_AUTH_CODE and that "
                    "IMAP/SMTP is enabled in QQ Mail settings."
                ) from exc
            yield conn
        finally:
            with contextlib.suppress(Exception):
                conn.logout()

    def _select(self, conn: imaplib.IMAP4_SSL, folder: str) -> int:
        typ, data = conn.select(imap_folder(folder), readonly=True)
        if typ != "OK":
            raise MailError(f"Folder {folder!r} not found. Use list_folders to see valid names.")
        try:
            return int(data[0])
        except (TypeError, ValueError, IndexError):
            return 0

    def _uid_search(self, conn: imaplib.IMAP4_SSL, criteria: list[str], literal: str | None = None) -> list[int]:
        if literal is not None:
            conn.literal = literal.encode("utf-8")
            typ, data = conn.uid("SEARCH", "CHARSET", "UTF-8", *criteria)
        else:
            typ, data = conn.uid("SEARCH", *(criteria or ["ALL"]))
        _check(typ, data, "SEARCH")
        raw = b" ".join(d for d in data if isinstance(d, bytes))
        return sorted(int(x) for x in raw.split())

    def _fetch_summaries(self, conn: imaplib.IMAP4_SSL, uids: list[int]) -> list[dict[str, Any]]:
        if not uids:
            return []
        uid_set = ",".join(str(u) for u in uids)
        typ, data = conn.uid("FETCH", uid_set, f"(UID FLAGS RFC822.SIZE BODY.PEEK[HEADER.FIELDS ({HEADER_FIELDS})])")
        _check(typ, data, "FETCH")
        by_uid: dict[int, dict[str, Any]] = {}
        for rec in _iter_fetch(data):
            uid = _meta_uid(rec.meta)
            if uid is not None:
                by_uid[uid] = _summary(uid, rec.meta, rec.payload)
        # newest first
        return [by_uid[u] for u in sorted(by_uid, reverse=True)]

    # -- public API (blocking) ----------------------------------------------

    def list_folders(self) -> list[dict[str, Any]]:
        with self._imap() as conn:
            typ, data = conn.list()
            _check(typ, data, "LIST")
        folders = []
        pattern = re.compile(rb'\((?P<flags>[^)]*)\) (?P<delim>"[^"]*"|NIL) (?P<name>.+)$')
        for line in data:
            if isinstance(line, tuple):  # name sent as a literal
                line = line[0].rsplit(b"{", 1)[0] + b'"' + line[1] + b'"'
            if not isinstance(line, bytes):
                continue
            m = pattern.match(line)
            if not m:
                continue
            name = m.group("name").decode("utf-8", "replace").strip()
            if name.startswith('"') and name.endswith('"'):
                name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
            flags = m.group("flags").decode("ascii", "replace").split()
            if "\\Noselect" in flags or "\\NoSelect" in flags:
                continue
            folders.append({"name": decode_mutf7(name), "flags": flags})
        return folders

    def list_messages(self, folder: str, limit: int, unread_only: bool) -> dict[str, Any]:
        with self._imap() as conn:
            total = self._select(conn, folder)
            uids = self._uid_search(conn, ["UNSEEN"] if unread_only else ["ALL"])
            messages = self._fetch_summaries(conn, uids[-limit:])
        return {"folder": folder, "total_in_folder": total, "matched": len(uids), "messages": messages}

    def search(self, folder: str, query: SearchQuery, limit: int) -> dict[str, Any]:
        note = None
        with self._imap() as conn:
            self._select(conn, folder)
            base = query.base_criteria()
            terms = query.string_terms()
            ascii_terms = [(k, v) for k, v in terms if v.isascii()]
            unicode_terms = [(k, v) for k, v in terms if not v.isascii()]
            inline = base + [x for k, v in ascii_terms for x in (k, _quote(v))]
            try:
                if not unicode_terms:
                    uids = set(self._uid_search(conn, inline))
                else:
                    # imaplib supports one literal per command, so run one SEARCH per
                    # non-ASCII term (literal last) and intersect.
                    uids = None
                    for key, value in unicode_terms:
                        found = set(self._uid_search(conn, inline + [key], literal=value))
                        uids = found if uids is None else uids & found
                    uids = uids or set()
                ordered = sorted(uids)
                messages = self._fetch_summaries(conn, ordered[-limit:])
                matched = len(ordered)
            except (MailError, imaplib.IMAP4.error) as exc:
                # Fall back to filtering recent headers client-side.
                note = (
                    f"Server-side search failed ({exc}); searched headers of the most recent "
                    f"{FALLBACK_SCAN_LIMIT} messages instead. Body text was not searched."
                )
                candidates = self._uid_search(conn, base)[-FALLBACK_SCAN_LIMIT:]
                summaries = self._fetch_summaries(conn, candidates)
                hits = [s for s in summaries if query.matches_headers(s)]
                matched = len(hits)
                messages = hits[:limit]
        result: dict[str, Any] = {"folder": folder, "matched": matched, "messages": messages}
        if note:
            result["note"] = note
        return result

    def get_message(self, folder: str, uid: int, max_chars: int) -> dict[str, Any]:
        with self._imap() as conn:
            self._select(conn, folder)
            typ, data = conn.uid("FETCH", str(uid), "(UID FLAGS RFC822.SIZE BODY.PEEK[])")
            _check(typ, data, "FETCH")
            records = [r for r in _iter_fetch(data) if _meta_uid(r.meta) == uid]
        if not records:
            raise MailError(f"No message with UID {uid} in {folder!r}.")
        rec = records[0]
        msg = message_from_bytes(rec.payload, policy=policy.compat32)
        text, fmt, attachments = extract_body(msg)
        truncated = len(text) > max_chars
        result = _summary(uid, rec.meta, rec.payload)
        result.update(
            {
                "folder": folder,
                "cc": _addresses(decode_header_value(msg.get("Cc"))),
                "reply_to": _addresses(decode_header_value(msg.get("Reply-To"))),
                "message_id": decode_header_value(msg.get("Message-ID")),
                "body": text[:max_chars],
                "body_format": fmt,
                "body_truncated": truncated,
                "body_length": len(text),
                "attachments": attachments,
            }
        )
        return result

    def _reply_headers(self, folder: str, uid: int) -> dict[str, str]:
        with self._imap() as conn:
            self._select(conn, folder)
            typ, data = conn.uid(
                "FETCH", str(uid), "(UID BODY.PEEK[HEADER.FIELDS (FROM REPLY-TO SUBJECT MESSAGE-ID REFERENCES)])"
            )
            _check(typ, data, "FETCH")
            records = [r for r in _iter_fetch(data) if _meta_uid(r.meta) == uid]
        if not records:
            raise MailError(f"No message with UID {uid} in {folder!r} to reply to.")
        msg = message_from_bytes(records[0].payload, policy=policy.compat32)
        return {k: decode_header_value(msg.get(k)) for k in ("From", "Reply-To", "Subject", "Message-ID", "References")}

    def send(
        self,
        to: list[str],
        subject: str,
        body: str,
        cc: list[str],
        bcc: list[str],
        html: bool,
        reply_to_uid: int | None,
        reply_folder: str,
    ) -> dict[str, Any]:
        if not self.config.enable_send:
            raise MailError("Sending is disabled on this server (QQMAIL_ENABLE_SEND=false).")

        msg = EmailMessage()
        if reply_to_uid is not None:
            orig = self._reply_headers(reply_folder, reply_to_uid)
            if not to:
                to = _addresses(orig["Reply-To"] or orig["From"])
            if not subject:
                subject = orig["Subject"]
                if not re.match(r"^\s*(re|回复)\s*[:：]", subject, re.I):
                    subject = "Re: " + subject
            if orig["Message-ID"]:
                msg["In-Reply-To"] = orig["Message-ID"]
                msg["References"] = (orig["References"] + " " + orig["Message-ID"]).strip()

        recipients = [*to, *cc, *bcc]
        if not to:
            raise MailError("At least one recipient in 'to' is required.")
        for addr in recipients:
            parsed = getaddresses([addr])
            if len(parsed) != 1 or "@" not in parsed[0][1]:
                raise MailError(f"Invalid email address: {addr!r}")

        msg["From"] = formataddr((self.config.display_name, self.config.address)) if self.config.display_name else self.config.address
        msg["To"] = ", ".join(to)
        if cc:
            msg["Cc"] = ", ".join(cc)
        msg["Subject"] = subject
        msg["Message-ID"] = make_msgid(domain=self.config.address.split("@")[-1])
        if html:
            msg.set_content(html_to_text(body))
            msg.add_alternative(body, subtype="html")
        else:
            msg.set_content(body)

        envelope = [a for _, a in getaddresses(recipients)]
        try:
            with smtplib.SMTP_SSL(
                self.config.smtp_host, self.config.smtp_port, context=self._ssl, timeout=self.config.timeout
            ) as smtp:
                smtp.login(self.config.address, self.config.auth_code)
                refused = smtp.send_message(msg, from_addr=self.config.address, to_addrs=envelope)
        except smtplib.SMTPAuthenticationError as exc:
            raise MailError("SMTP login failed. Check QQMAIL_AUTH_CODE and that SMTP is enabled.") from exc
        except (smtplib.SMTPException, OSError) as exc:
            raise MailError(f"Sending failed: {exc}") from exc
        return {
            "sent": True,
            "message_id": msg["Message-ID"],
            "to": to,
            "cc": cc,
            "bcc_count": len(bcc),
            "subject": subject,
            "refused": {k: v[1].decode("utf-8", "replace") for k, v in (refused or {}).items()},
        }
