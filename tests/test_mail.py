import contextlib
from email.message import EmailMessage

import pytest

from qqmail_mcp import mail
from qqmail_mcp.config import MailConfig
from qqmail_mcp.mail import (
    MailError, QQMailClient, SearchQuery, _iter_fetch, decode_header_value, decode_mutf7,
    encode_mutf7, extract_body,
)

CFG = MailConfig(address="me@qq.com", auth_code="x" * 16)


def test_mutf7_known_values():
    assert encode_mutf7("已发送") == "&XfJT0ZAB-"
    assert decode_mutf7("&XfJT0ZAB-") == "已发送"
    assert encode_mutf7("A&B") == "A&-B"
    for name in ["INBOX", "其他文件夹/工作", "Sent Messages", "混合 mixed & 符号", "😀emoji"]:
        assert decode_mutf7(encode_mutf7(name)) == name


def test_decode_headers_rfc2047_and_raw_gbk():
    assert decode_header_value("=?gb2312?B?suLK1A==?=") == "测试"
    raw = "主题".encode("gbk").decode("ascii", "surrogateescape")
    assert decode_header_value(raw) == "主题"


def test_extract_body_html_gbk_with_attachment():
    msg = EmailMessage()
    msg["Subject"] = "x"
    msg.set_content("<html><style>p{}</style><p>你好&nbsp;世界</p><br>第二行</html>", subtype="html", charset="gbk")
    msg.add_attachment(b"12345", maintype="application", subtype="pdf", filename="报告.pdf")
    text, fmt, atts = extract_body(mail.message_from_bytes(msg.as_bytes()))
    assert fmt == "html-converted"
    assert "你好 世界" in text and "第二行" in text and "p{}" not in text
    assert atts == [{"filename": "报告.pdf", "content_type": "application/pdf", "size": 5}]


def test_iter_fetch_flags_after_literal():
    data = [
        (b"1 (UID 7 RFC822.SIZE 10 BODY[HEADER.FIELDS (FROM)] {9}", b"From: a\r\n"),
        b" FLAGS (\\Seen))",
        (b"2 (UID 9 FLAGS () BODY[HEADER.FIELDS (FROM)] {9}", b"From: b\r\n"),
        b")",
    ]
    recs = list(_iter_fetch(data))
    assert [mail._meta_uid(r.meta) for r in recs] == [7, 9]
    assert mail._meta_flags(recs[0].meta) == ["\\Seen"]
    assert mail._meta_flags(recs[1].meta) == []


def _searchable(raw):
    from email import message_from_bytes, policy
    m = message_from_bytes(raw, policy=policy.default)
    return str(m["Subject"]) + str(m["From"]) + m.get_content()


class FakeIMAP:
    """Minimal stand-in for imaplib.IMAP4_SSL after login."""

    def __init__(self, messages, fail_search=False):
        self.messages = messages  # uid -> (flags, raw bytes)
        self.fail_search = fail_search
        self.literal = None
        self.commands = []

    def select(self, mailbox, readonly=False):
        self.commands.append(("SELECT", mailbox))
        if mailbox == '"Nope"':
            return "NO", [b"no such folder"]
        return "OK", [str(len(self.messages)).encode()]

    def uid(self, cmd, *args):
        self.commands.append((cmd, args, self.literal))
        if cmd == "SEARCH":
            lit, self.literal = self.literal, None
            if self.fail_search and ("CHARSET" in args or "TEXT" in args):
                return "NO", [b"SEARCH not supported"]
            uids = sorted(self.messages)
            if "UNSEEN" in args:
                uids = [u for u in uids if "\\Seen" not in self.messages[u][0]]
            if lit is not None:
                uids = [u for u in uids if lit.decode() in _searchable(self.messages[u][1])]
            return "OK", [" ".join(map(str, uids)).encode()]
        if cmd == "FETCH":
            out = []
            for u in map(int, args[0].split(",")):
                flags, raw = self.messages[u]
                out.append((f"{u} (UID {u} FLAGS ({flags}) RFC822.SIZE {len(raw)} BODY[] {{{len(raw)}}}".encode(), raw))
                out.append(b")")
            return "OK", out
        raise AssertionError(cmd)


def _raw(subject, frm="Alice <a@x.com>", body="hello"):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"], m["Date"] = frm, "me@qq.com", subject, "Mon, 7 Dec 2026 10:00:00 +0800"
    m["Message-ID"] = f"<{abs(hash(subject))}@x.com>"
    m.set_content(body)
    return m.as_bytes()


@pytest.fixture
def fake(monkeypatch):
    conn = FakeIMAP({
        1: ("\\Seen", _raw("周报", body="本周进展")),
        2: ("", _raw("Invoice", frm="Bob <b@y.com>")),
        3: ("", _raw("周会通知")),
    })
    client = QQMailClient(CFG)
    monkeypatch.setattr(client, "_imap", lambda: contextlib.nullcontext(conn))
    return client, conn


def test_list_messages_newest_first(fake):
    client, _ = fake
    res = client.list_messages("INBOX", 2, False)
    assert [m["uid"] for m in res["messages"]] == [3, 2]
    assert res["matched"] == 3
    assert res["messages"][0]["subject"] == "周会通知"
    assert res["messages"][0]["unread"] is True
    assert client.list_messages("INBOX", 10, True)["matched"] == 2


def test_search_unicode_uses_literal(fake):
    client, conn = fake
    res = client.search("INBOX", SearchQuery(subject="周", since="2026-12-01"), 10)
    assert {m["uid"] for m in res["messages"]} == {1, 3}
    search = [c for c in conn.commands if c[0] == "SEARCH"][0]
    assert search[1] == ("CHARSET", "UTF-8", "SINCE", "01-Dec-2026", "SUBJECT")
    assert search[2] == "周".encode()


def test_search_ascii_inline_and_quoting(fake):
    client, conn = fake
    client.search("INBOX", SearchQuery(from_='b"ob'), 10)
    search = [c for c in conn.commands if c[0] == "SEARCH"][0]
    assert search[1] == ("FROM", '"b\\"ob"')


def test_search_fallback_when_server_rejects(fake):
    client, conn = fake
    conn.fail_search = True
    res = client.search("INBOX", SearchQuery(subject="周会"), 10)
    assert [m["uid"] for m in res["messages"]] == [3]
    assert "note" in res


def test_bad_date_and_folder(fake):
    client, _ = fake
    with pytest.raises(MailError):
        client.search("INBOX", SearchQuery(since="12/01/2026"), 10)
    with pytest.raises(MailError, match="list_folders"):
        client.list_messages("Nope", 10, False)


def test_get_message(fake):
    client, _ = fake
    res = client.get_message("INBOX", 1, 3)
    assert res["subject"] == "周报"
    assert res["body"] == "本周进"
    assert res["body_truncated"] is True


class FakeSMTP:
    sent = []

    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def login(self, user, code):
        assert (user, code) == (CFG.address, CFG.auth_code)

    def send_message(self, msg, from_addr, to_addrs):
        FakeSMTP.sent.append((msg, from_addr, to_addrs))
        return {}


def test_send_reply_threads_and_bcc(fake, monkeypatch):
    client, _ = fake
    FakeSMTP.sent.clear()
    monkeypatch.setattr(mail.smtplib, "SMTP_SSL", FakeSMTP)
    res = client.send([], "", "收到", [], ["hidden@z.com"], False, 2, "INBOX")
    msg, frm, rcpt = FakeSMTP.sent[0]
    assert res["to"] == ["Bob <b@y.com>"]
    assert msg["Subject"] == "Re: Invoice"
    assert msg["In-Reply-To"] and msg["References"]
    assert "Bcc" not in msg
    assert rcpt == ["b@y.com", "hidden@z.com"]


def test_send_validation(fake, monkeypatch):
    client, _ = fake
    monkeypatch.setattr(mail.smtplib, "SMTP_SSL", FakeSMTP)
    with pytest.raises(MailError, match="Invalid"):
        client.send(["not-an-address"], "s", "b", [], [], False, None, "INBOX")
    with pytest.raises(MailError, match="recipient"):
        client.send([], "s", "b", [], [], False, None, "INBOX")
    off = QQMailClient(MailConfig(address="me@qq.com", auth_code="x", enable_send=False))
    with pytest.raises(MailError, match="disabled"):
        off.send(["a@b.com"], "s", "b", [], [], False, None, "INBOX")
