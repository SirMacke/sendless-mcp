import base64
import io
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from email.header import decode_header, make_header
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import MagicMock, Mock, call, patch

import sendless_mcp
from sendless_mcp import config
from sendless_mcp import core as mail

# Three fixture mailboxes: one with reply aliases, two without.
FIXTURE = config.parse({
    "outbox": "/nonexistent/mail-outbox",
    "mailboxes": {
        "example": {
            "address": "contact@example.org",
            "imap_host": "imap.example.org",
            "reply_aliases": ["contact@example.net", "info@example.com", "team@example.org"],
        },
        "alpha": {"address": "admin@alpha.example", "imap_host": "imap.example.org"},
        "beta": {"address": "admin@beta.example", "imap_host": "imap.example.org"},
    },
})
MAILBOXES = FIXTURE.mailboxes
mail.use(FIXTURE, "example", client=False)


class MailBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.imap = Mock()
        self.imap.select.return_value = ("OK", [b"2"])
        responses = {"UIDVALIDITY": b"10", "PERMANENTFLAGS": rb"(\Seen \*)"}
        self.imap.response.side_effect = lambda name: (name, [responses[name]])
        self.context = MagicMock()
        self.context.__enter__.return_value = self.imap
        self.connect = Mock(return_value=self.context)

    def run_tool(self, name, **args):
        return mail.dispatch({"name": name, "arguments": args}, self.connect)

    def test_rejects_unsafe_actions_before_authentication(self):
        attempts = [
            {"name": name, "arguments": {}}
            for name in ("delete", "send", "STORE", "EXPUNGE", "move", "append", "raw")
        ]
        attempts += [
            {"name": "list_inbox", "arguments": {"mailbox": "Sent"}},
            {"name": "read_message", "arguments": {"message": "10:2\r\nSTORE 1 +FLAGS (\\Deleted)"}},
            {"name": "save_draft", "arguments": {"to": "test@example.com\r\nBcc: x@other.example", "subject": "a", "body": "b"}},
            {"name": "save_draft", "arguments": {"to": "test@example.com", "subject": "a", "body": "b", "from": "other@example.com"}},
            {"name": "set_read", "arguments": {"message": "example:10:2", "read": True, "flag": r"\Deleted"}},
            {"name": "set_junk", "arguments": {"message": "example:10:2", "junk": "true"}},
            {"name": "set_junk", "arguments": {"message": "example:10:2", "junk": True, "folder": "Junk"}},
        ]
        for request in attempts:
            with self.subTest(request=request), self.assertRaises(mail.MailError):
                mail.dispatch(request, self.connect)
        self.connect.assert_not_called()

    def test_read_uses_examine_and_peek(self):
        raw = b"Subject: Fixture\r\nContent-Type: text/plain\r\n\r\nHello"
        self.imap.uid.return_value = ("OK", [(b"1 (RFC822.SIZE 53 BODY[]<0> {53}", raw)])
        entry = self.run_tool("read_message", message="example:10:2")
        self.assertEqual(entry["body"], "Hello")
        self.imap.select.assert_called_once_with("INBOX", readonly=True)
        self.imap.uid.assert_called_once_with("FETCH", "2", "(RFC822.SIZE BODY.PEEK[]<0.262144>)")

    def test_disconnected_client_does_not_stop_broker(self):
        broker, client = socket.socketpair()
        client.sendall(b'{"name":"delete","arguments":{}}\n')
        client.close()

        mail.serve_client(broker, self.connect)

        self.assertEqual(broker.fileno(), -1)
        self.connect.assert_not_called()

    def test_stale_reference_stops_before_fetching(self):
        with self.assertRaises(mail.MailError):
            self.run_tool("read_message", message="example:11:2")
        self.imap.uid.assert_not_called()

    def test_inbox_listing_uses_stable_refs_and_peeks_headers(self):
        self.imap.uid.side_effect = [
            ("OK", [b"7 8"]),
            ("OK", [(b"1 (UID 7 BODY[HEADER] {18}", b"Subject: older\r\n\r\n"),
                    (b"2 (UID 8 BODY[HEADER] {18}", b"Subject: newer\r\n\r\n")]),
        ]
        entries = self.run_tool("list_inbox", limit=2, before="example:10:9")
        self.assertEqual([entry["message"] for entry in entries], ["example:10:8", "example:10:7"])
        self.imap.select.assert_called_once_with("INBOX", readonly=True)
        self.assertEqual(self.imap.uid.call_args_list, [
            call("SEARCH", None, "UID", "1:8"),
            call("FETCH", b"7,8", f"(UID {mail.HEADERS})"),
        ])

    def test_references_are_scoped_to_their_mailbox(self):
        pairs = (("alpha", "beta"), ("beta", "alpha"))
        for key, other in pairs:
            with self.subTest(mailbox=key), patch.object(mail, "MAILBOX", MAILBOXES[key]):
                self.connect.reset_mock()
                for ref in ("10:8", "example:10:8", f"{other}:10:8"):
                    with self.assertRaises(mail.MailError):
                        self.run_tool("read_message", message=ref)
                self.connect.assert_not_called()
                self.imap.uid.side_effect = [
                    ("OK", [b"8"]),
                    ("OK", [(b"2 (UID 8 BODY[HEADER] {18}", b"Subject: Fixture\r\n\r\n")]),
                    ("OK", [(b"2 (RFC822.SIZE 5 BODY[]<0> {5}", b"\r\nHello")]),
                ]
                ref = self.run_tool("list_inbox", limit=1)[0]["message"]
                self.assertEqual(ref, f"{key}:10:8")
                self.assertEqual(self.run_tool("read_message", message=ref)["body"], "Hello")

    def test_draft_uses_special_use_folder_and_deduplicates(self):
        self.imap.list.return_value = ("OK", [
            b'(\\HasNoChildren \\Sent) "/" "Sent"',
            b'(\\HasNoChildren \\Drafts) "/" "Drafts"',
        ])
        self.imap.uid.side_effect = [("OK", [b""]), ("OK", [b"42"])]
        self.imap.append.return_value = ("OK", [b"saved"])
        args = {"to": "test@example.com", "subject": "Fixture", "body": "Reply text"}
        saved = self.run_tool("save_draft", **args)
        duplicate = self.run_tool("save_draft", **args)
        self.assertEqual(saved["message_id"], duplicate["message_id"])
        self.assertEqual((saved["status"], duplicate["status"]), ("saved", "already_saved"))
        self.assertEqual(self.imap.append.call_count, 1)
        folder, flags, _, payload = self.imap.append.call_args.args
        self.assertEqual((folder, flags), ('"Drafts"', r"(\Draft)"))
        self.assertEqual(BytesParser(policy=policy.default).parsebytes(payload)["From"], mail.MAILBOX.address)

    def test_draft_uses_its_mailbox_sender(self):
        self.imap.list.return_value = ("OK", [b'(\\HasNoChildren \\Drafts) "/" "Drafts"'])
        self.imap.uid.return_value = ("OK", [b""])
        self.imap.append.return_value = ("OK", [b"saved"])
        for key in ("alpha", "beta"):
            with self.subTest(mailbox=key), patch.object(mail, "MAILBOX", MAILBOXES[key]):
                saved = self.run_tool("save_draft", to="test@example.com", subject="Fixture", body="Draft text")
                message = BytesParser(policy=policy.default).parsebytes(self.imap.append.call_args.args[3])
                self.assertEqual(message["From"], f"admin@{key}.example")
                self.assertEqual(message["Message-ID"], saved["message_id"])
                self.assertTrue(saved["message_id"].endswith(f"@{key}.example>"))

    def test_draft_preserves_long_message_ids_on_the_wire(self):
        parent = "<" + "p" * 160 + "@example.com>"
        references = [f"<{index}-{'r' * 260}@example.com>" for index in range(8)]
        raw = (f"Message-ID: {parent}\r\nReferences: " + "\r\n ".join(references) + "\r\n\r\n").encode("ascii")
        self.imap.list.return_value = ("OK", [b'(\\HasNoChildren \\Drafts) "/" "Drafts"'])
        self.imap.uid.side_effect = [("OK", [(b"1 (UID 2)", raw)]), ("OK", [b""])]
        self.imap.append.return_value = ("OK", [b"saved"])

        self.run_tool("save_draft", to="buyer@example.com", subject="Re: Fixture", body="Reply", reply_to="example:10:2")

        payload = self.imap.append.call_args.args[3]
        raw_fields = dict(BytesParser(policy=policy.default).parsebytes(payload).raw_items())
        self.assertEqual(raw_fields["In-Reply-To"], parent)
        self.assertEqual(raw_fields["References"].split(), [*references, parent])
        self.assertTrue(all(len(line) <= 998 for line in payload.split(b"\r\n")))

    def test_alias_draft_replies_to_buyer_from_original_site(self):
        raw = (
            b"To: Example Net <contact@example.net>\r\nCc:\r\nFrom: Example Net <contact@example.net>\r\n"
            b"Reply-To: Buyer <buyer@example.com>\r\nMessage-ID: <form@example.net>\r\n\r\n"
        )
        self.imap.list.return_value = ("OK", [b'(\\HasNoChildren \\Drafts) "/" "Drafts"'])
        self.imap.uid.side_effect = [
            ("OK", [(b"1 (UID 2 BODY[HEADER] {106}", raw)]),
            ("OK", [b""]),
        ]
        self.imap.append.return_value = ("OK", [b"saved"])
        saved = self.run_tool("save_draft", to="buyer@example.com", subject="Re: Fixture",
                              body="Reply text", from_address="contact@example.net", reply_to="example:10:2")

        folder, flags, _, payload = self.imap.append.call_args.args
        message = BytesParser(policy=policy.default).parsebytes(payload)
        self.assertEqual((folder, flags), ('"Drafts"', r"(\Draft)"))
        self.assertEqual((message["From"], message["To"], message["In-Reply-To"]),
                         ("contact@example.net", "buyer@example.com", "<form@example.net>"))
        self.assertEqual(saved["from"], "contact@example.net")
        self.assertEqual(message["Message-ID"], saved["message_id"])
        self.assertTrue(saved["message_id"].endswith("@example.net>"))

    def test_alias_draft_rejects_unrelated_or_ambiguous_original(self):
        cases = [
            (b"To: contact@example.org\r\nFrom: buyer@example.com\r\n", "buyer@example.com"),
            (b"To: contact@example.net, team@example.org\r\nFrom: buyer@example.com\r\n", "buyer@example.com"),
            (b"To: contact@example.net\r\nCc: extra@example.com\r\nFrom: buyer@example.com\r\n", "buyer@example.com"),
            (b"To: contact@example.net\r\nFrom: buyer@example.com\r\n", "different@example.com"),
            (b"To: contact@example.net\r\nFrom: Buyer@example.com\r\n", "buyer@example.com"),
            (b"To: contact@example.net\r\nFrom: buyer@example.com\r\nReply-To: direct@example.com\r\n", "buyer@example.com"),
        ]
        for headers, recipient in cases:
            with self.subTest(headers=headers, recipient=recipient), self.assertRaises(mail.MailError):
                raw = headers + b"Message-ID: <thread@example.com>\r\n\r\n"
                self.imap.uid.return_value = ("OK", [(b"1 (UID 2 BODY[HEADER] {92}", raw)])
                self.run_tool("save_draft", to=recipient, subject="Re: Fixture", body="Reply text",
                              from_address="contact@example.net", reply_to="example:10:2")
        self.imap.append.assert_not_called()

    def test_alias_option_requires_configured_alias_and_inbox_reference(self):
        args = {"to": "buyer@example.com", "subject": "Fixture", "body": "Reply text"}
        with self.assertRaises(mail.MailError):
            self.run_tool("save_draft", **args, from_address="contact@example.net")
        with self.assertRaises(mail.MailError):
            self.run_tool("save_draft", **args, from_address="other@example.com", reply_to="example:10:2")
        for key in MAILBOXES:
            with self.subTest(key=key), patch.object(mail, "MAILBOX", MAILBOXES[key]):
                tools = mail.mcp_request({"method": "tools/list"})["tools"]
                draft = next(spec for spec in tools if spec["name"] == "save_draft")
                self.assertEqual("from_address" in draft["inputSchema"]["properties"], key == "example")
                if key != "example":
                    with self.assertRaises(mail.MailError):
                        self.run_tool("save_draft", **args, from_address="contact@example.net", reply_to=f"{key}:10:2")
        self.connect.assert_not_called()

    def test_no_drafts_role_fails_closed(self):
        self.imap.list.return_value = ("OK", [b'(\\HasNoChildren \\Sent) "/" "Sent"'])
        with self.assertRaises(mail.MailError):
            self.run_tool("save_draft", to="test@example.com", subject="a", body="b")
        self.imap.append.assert_not_called()

    def test_sent_lookup_pages_by_scoped_uid_and_quotes_literal_search(self):
        self.imap.list.return_value = ("OK", [
            b'(\\HasNoChildren \\Sent) "/" "Sent Mail"',
            b'(\\HasNoChildren \\Drafts) "/" "Drafts"',
        ])
        self.imap.uid.side_effect = [
            ("OK", [b"7 5"]),
            ("OK", [(b"2 (UID 7 BODY[HEADER] {46}", b"Subject: Earlier quote\r\nTo: test@example.com\r\n\r\n")]),
        ]
        entries = self.run_tool(
            "search_sent", field="text", query=r'quote "a\b"', before="example:sent:10:8", limit=1
        )
        self.assertEqual(entries[0]["message"], "example:sent:10:7")
        self.assertEqual(entries[0]["to"], "test@example.com")
        self.imap.select.assert_called_once_with('"Sent Mail"', readonly=True)
        self.assertEqual(self.imap.uid.call_args_list, [
            call("SEARCH", None, "UID", "1:7", "TEXT", r'"quote \"a\\b\""'),
            call("FETCH", b"7", f"(UID {mail.SEARCH_HEADERS})"),
        ])

    def test_draft_thread_lookup_and_readback(self):
        self.imap.list.return_value = ("OK", [b'(\\HasNoChildren \\Drafts) "/" "Drafts"'])
        original = "<original@buyer.example>"
        raw = (
            f"From: contact@example.org\r\nTo: buyer@example.com\r\nBcc: hidden@example.com\r\n"
            f"In-Reply-To: {original}\r\nContent-Type: text/plain\r\n\r\nDraft text"
        ).encode("ascii")
        self.imap.uid.side_effect = [
            ("OK", [b"42"]),
            ("OK", [(b"2 (UID 42 BODY[HEADER] {50}", f"In-Reply-To: {original}\r\n\r\n".encode("ascii"))]),
            ("OK", [(b"2 (BODY[]<0> {138}", raw)]),
            ("OK", [b"42"]),
        ]
        [candidate] = self.run_tool("search_drafts", field="reply_to", query=original)
        entry = self.run_tool("read_message", message=candidate["message"])
        self.assertEqual(entry["message"], "example:drafts:10:42")
        self.assertEqual(entry["in-reply-to"], original)
        self.assertEqual(entry["from"], "contact@example.org")
        self.assertEqual(entry["bcc"], "hidden@example.com")
        self.assertEqual(entry["body"], "Draft text")
        self.assertTrue(entry["is_draft"])
        self.assertEqual(self.imap.select.call_args_list, [call('"Drafts"', readonly=True)] * 2)
        self.assertEqual(self.imap.uid.call_args_list, [
            call("SEARCH", None, "OR", "HEADER", "In-Reply-To", f'"{original}"',
                 "HEADER", "References", f'"{original}"'),
            call("FETCH", b"42", f"(UID {mail.SEARCH_HEADERS})"),
            call("FETCH", "42", "(RFC822.SIZE BODY.PEEK[]<0.262144>)"),
            call("SEARCH", None, "UID", "42", "DRAFT"),
        ])
        self.imap.append.assert_not_called()

    def test_search_does_not_accept_folder_overrides_or_cross_folder_refs(self):
        attempts = [
            ("search_sent", {"field": "to", "query": "buyer@example.com", "folder": "Junk"}),
            ("search_sent", {"field": "to", "query": "buyer@example.com", "before": "example:drafts:10:8"}),
            ("search_sent", {"field": "text", "query": "term\r\nUID FETCH 7 BODY[]"}),
            ("search_drafts", {"field": "text", "query": "not allowed"}),
            ("search_drafts", {"field": "reply_to", "query": "without-an-id"}),
            ("list_inbox", {"before": "example:sent:10:8"}),
            ("save_draft", {"to": "buyer@example.com", "subject": "Example", "body": "Text",
                            "reply_to": "example:sent:10:8"}),
        ]
        for name, args in attempts:
            with self.subTest(name=name, args=args), self.assertRaises(mail.MailError):
                self.run_tool(name, **args)
        self.connect.assert_not_called()

    def test_all_mailboxes_have_the_same_tools_and_isolated_references(self):
        expected = {"list_inbox", "read_message", "save_draft", "update_draft", "search_sent", "search_drafts", "set_read", "set_junk"}
        for key in ("example", "alpha", "beta"):
            with self.subTest(key=key), patch.object(mail, "MAILBOX", MAILBOXES[key]):
                names = {tool["name"] for tool in mail.mcp_request({"method": "tools/list"})["tools"]}
                self.assertEqual(names, expected)
                other = "alpha" if key == "example" else "example"
                with self.assertRaises(mail.MailError):
                    self.run_tool("search_sent", field="text", query="buyer", before=f"{other}:sent:10:8")
                with self.assertRaises(mail.MailError):
                    self.run_tool("read_message", message=f"{other}:sent:10:8")
                with self.assertRaises(mail.MailError):
                    self.run_tool("set_read", message=f"{other}:drafts:10:8", read=True)
        self.connect.assert_not_called()

    def test_sent_and_drafts_lookups_scope_new_references(self):
        self.imap.list.return_value = ("OK", [
            b'(\\HasNoChildren \\Sent) "/" "Sent"',
            b'(\\HasNoChildren \\Drafts) "/" "Drafts"',
        ])
        for key in ("alpha", "beta"):
            for scope in ("sent", "drafts"):
                with self.subTest(key=key, scope=scope), patch.object(mail, "MAILBOX", MAILBOXES[key]):
                    self.imap.uid.side_effect = [
                        ("OK", [b"7"]),
                        ("OK", [(b"1 (UID 7 BODY[HEADER] {18}", b"Subject: fixture\r\n\r\n")]),
                    ]
                    [entry] = self.run_tool(f"search_{scope}", field="to", query="test@example.com")
                    self.assertEqual(entry["message"], f"{key}:{scope}:10:7")

    def test_mark_read_and_unread_change_only_seen(self):
        flags = rb"1 (UID 42 FLAGS (\Answered))"
        seen = rb"1 (FLAGS (\Seen \Answered) UID 42)"
        for read, original, updated, mode in ((True, flags, seen, "+"), (False, seen, flags, "-")):
            with self.subTest(read=read):
                self.imap.reset_mock()
                self.imap.uid.side_effect = [("OK", [original]), ("OK", [None]), ("OK", [updated])]
                entry = self.run_tool("set_read", message="example:10:42", read=read)
                self.assertEqual(entry, {"message": "example:10:42", "read": read})
                self.imap.select.assert_called_once_with("INBOX", readonly=False)
                self.assertEqual(self.imap.uid.call_args_list, [
                    call("FETCH", "42", "(UID FLAGS)"),
                    call("STORE", "42", f"{mode}FLAGS.SILENT", rb"(\Seen)"),
                    call("FETCH", "42", "(UID FLAGS)"),
                ])

    def test_set_and_clear_junk_in_place_preserves_other_flags(self):
        self.imap.list.return_value = ("OK", [b'(\\HasNoChildren \\Sent) "/" "Sent"'])
        self.imap.uid.side_effect = [
            ("OK", [rb"1 (UID 42 FLAGS (\Seen $NotJunk))"]),
            ("OK", [None]), ("OK", [None]),
            ("OK", [rb"1 (UID 42 FLAGS (\Seen $Junk))"]),
            ("OK", [rb"1 (UID 42 FLAGS (\Seen $Junk))"]),
            ("OK", [None]), ("OK", [rb"1 (UID 42 FLAGS (\Seen))"]),
        ]
        with patch.object(mail, "MAILBOX", MAILBOXES["alpha"]):
            ref = "alpha:sent:10:42"
            self.assertTrue(self.run_tool("set_junk", message=ref, junk=True)["junk"])
            self.assertFalse(self.run_tool("set_junk", message=ref, junk=False)["junk"])
        self.assertEqual(self.imap.select.call_args_list, [call('"Sent"', readonly=False)] * 2)
        self.assertEqual(self.imap.uid.call_args_list, [
            call("FETCH", "42", "(UID FLAGS)"),
            call("STORE", "42", "+FLAGS.SILENT", b"($Junk)"),
            call("STORE", "42", "-FLAGS.SILENT", b"($notjunk)"),
            call("FETCH", "42", "(UID FLAGS)"),
            call("FETCH", "42", "(UID FLAGS)"),
            call("STORE", "42", "-FLAGS.SILENT", b"($Junk)"),
            call("FETCH", "42", "(UID FLAGS)"),
        ])
        self.imap.expunge.assert_not_called()

    def test_flag_changes_reject_stale_missing_or_unsupported_targets(self):
        with self.assertRaisesRegex(mail.MailError, "folder changed"):
            self.run_tool("set_read", message="example:11:42", read=True)
        self.imap.uid.assert_not_called()
        self.imap.uid.return_value = ("OK", [b"1 (UID 43 FLAGS ())"])
        with self.assertRaisesRegex(mail.MailError, "did not return flags"):
            self.run_tool("set_junk", message="example:10:42", junk=True)
        self.imap.uid.assert_called_once_with("FETCH", "42", "(UID FLAGS)")
        self.imap.reset_mock()
        self.imap.response.side_effect = [("UIDVALIDITY", [b"10"]), ("PERMANENTFLAGS", [rb"(\Seen)"])]
        self.imap.uid.return_value = ("OK", [b"1 (UID 42 FLAGS ())"])
        with self.assertRaisesRegex(mail.MailError, "does not allow this flag"):
            self.run_tool("set_junk", message="example:10:42", junk=True)
        self.imap.uid.assert_called_once_with("FETCH", "42", "(UID FLAGS)")

    def test_flag_changes_report_a_server_that_does_not_keep_the_flag(self):
        unchanged = ("OK", [b"1 (UID 42 FLAGS ())"])
        self.imap.uid.side_effect = [unchanged, ("OK", [None]), unchanged]
        with self.assertRaisesRegex(mail.MailError, "did not confirm"):
            self.run_tool("set_read", message="example:10:42", read=True)

    def test_sent_read_fails_closed_when_role_is_ambiguous_or_reference_is_stale(self):
        sent = b'(\\HasNoChildren \\Sent) "/" "Sent"'
        self.imap.list.return_value = ("OK", [sent, b'(\\HasNoChildren \\Sent) "/" "Other Sent"'])
        with self.assertRaises(mail.MailError):
            self.run_tool("read_message", message="example:sent:10:7")
        self.imap.select.assert_not_called()
        self.imap.list.return_value = ("OK", [sent])
        with self.assertRaises(mail.MailError):
            self.run_tool("read_message", message="example:sent:11:7")
        self.imap.uid.assert_not_called()

    def test_sent_cc_search_finds_copied_buyers(self):
        self.imap.list.return_value = ("OK", [b'(\\HasNoChildren \\Sent) "/" "Sent"'])
        self.imap.uid.return_value = ("OK", [b""])
        self.assertEqual(self.run_tool("search_sent", field="cc", query="buyer@example.com"), [])
        self.imap.uid.assert_called_once_with("SEARCH", None, "CC", '"buyer@example.com"')

    def test_long_non_ascii_headers_stay_within_response_budget(self):
        subject = "📝" * 1_300
        raw = f"Subject: {subject}\r\n\r\n".encode("utf-8")
        ids = list(range(1, 31))
        self.imap.uid.side_effect = [
            ("OK", [" ".join(str(uid) for uid in ids).encode("ascii")]),
            ("OK", [(f"1 (UID {uid} BODY[HEADER] {{{len(raw)}}}".encode("ascii"), raw)
                    for uid in ids]),
        ]
        entries = self.run_tool("list_inbox", limit=30)
        self.assertEqual(len(entries), 30)
        for entry in entries:
            self.assertEqual(entry["truncated_headers"], ["subject"])
            self.assertLessEqual(len(json.dumps(entry["subject"], ensure_ascii=False).encode("utf-8")),
                                 mail.HEADER_VALUE_LIMIT)
        stream = io.BytesIO()
        mail.write_line(stream, {"data": entries})
        stream.seek(0)
        self.assertEqual(mail.read_line(stream, mail.RESPONSE_LIMIT), {"data": entries})

    def test_bad_broker_frame_is_a_tool_error(self):
        with patch.object(mail, "call_broker", side_effect=mail.MailError("Response exceeded the limit.")):
            result = mail.mcp_request({"method": "tools/call", "params": {"name": "list_inbox"}})
        self.assertTrue(result["isError"])
        self.assertEqual(json.loads(result["content"][0]["text"]), {"error": "Response exceeded the limit."})


def serve_bytes(chunks, connect, pause=0.0):
    """Run serve_client on one end of a socket pair while a thread sends chunks; return the reply line."""
    broker, client = socket.socketpair()

    def send():
        try:
            for chunk in chunks:
                client.sendall(chunk)
                time.sleep(pause)
        except OSError:
            pass  # The broker gave up and closed its end.

    sender = threading.Thread(target=send)
    sender.start()
    mail.serve_client(broker, connect)
    sender.join()
    client.settimeout(5)
    with client, client.makefile("rb") as stream:
        return stream.readline()


class FakeDraftsImap:
    """A small stateful IMAP server for the fixed commands update_draft sends."""

    def __init__(self, drafts=(), inbox=(), capabilities=b"IMAP4rev1 UIDPLUS MOVE", trash=True):
        self.folders = {"INBOX": dict(inbox), '"Drafts"': dict(drafts), '"Sent"': {}, '"Trash"': {}}
        self.validity = {"INBOX": b"10", '"Drafts"': b"10", '"Sent"': b"10", '"Trash"': b"20"}
        self.permanent = rb"(\Answered \Seen \Deleted \Draft \*)"
        self.capabilities = capabilities
        self.trash = trash
        self.next_uid = {folder: 100 for folder in self.folders}
        self.codes = {}
        self.selected = None
        self.calls = []
        self.fail_append = False
        self.fail_copy = False
        self.copyuid = True
        self.appenduid = True
        self.fail_expunge = False
        self.expunge_keeps = False
        self.after_append = None

    @staticmethod
    def message(raw, *flags):
        return {"flags": set(flags), "raw": raw}

    def capability(self):
        return ("OK", [self.capabilities])

    def list(self, *args):
        rows = [b'(\\HasNoChildren \\Sent) "/" "Sent"', b'(\\HasNoChildren \\Drafts) "/" "Drafts"']
        if self.trash:
            rows.append(b'(\\HasNoChildren \\Trash) "/" "Trash"')
        return ("OK", rows)

    def select(self, folder, readonly=True):
        self.calls.append(("SELECT", folder, readonly))
        self.selected, self.readonly = folder, readonly
        return ("OK", [str(len(self.folders[folder])).encode("ascii")])

    def response(self, name):
        if name == "UIDVALIDITY":
            return (name, [self.validity[self.selected]])
        if name == "PERMANENTFLAGS":
            return (name, [self.permanent])
        return (name, self.codes.pop(name, [None]))

    def store_new(self, folder, item):
        uid = self.next_uid[folder]
        self.next_uid[folder] += 1
        self.folders[folder][uid] = item
        return uid

    def append(self, folder, flags, date, payload):
        self.calls.append(("APPEND", folder, flags))
        if self.fail_append:
            return ("NO", [b"Quota exceeded"])
        uid = self.store_new(folder, self.message(payload, *mail.imaplib.ParseFlags(b"FLAGS " + flags.encode())))
        if self.appenduid:
            self.codes.setdefault("APPENDUID", []).append(self.validity[folder] + b" %d" % uid)
        if self.after_append:
            self.after_append(self)
        return ("OK", [b"APPEND completed"])

    def expunge(self):
        raise AssertionError("A plain EXPUNGE would remove every deleted message in the folder.")

    def uid(self, command, *args):
        self.calls.append((command, *args))
        box = self.folders[self.selected]
        if command == "FETCH":
            uid, items = int(args[0]), args[1]
            if uid not in box:
                return ("OK", [None])
            item = box[uid]
            if items == "(UID FLAGS RFC822.SIZE)":
                flags = b" ".join(sorted(item["flags"]))
                return ("OK", [b"1 (UID %d FLAGS (%s) RFC822.SIZE %d)" % (uid, flags, len(item["raw"]))])
            if "BODY.PEEK[]" in items:
                raw = item["raw"]
                return ("OK", [(b"1 (UID %d RFC822.SIZE %d BODY[]<0> {%d}" % (uid, len(raw), len(raw)), raw), b")"])
            header = item["raw"].split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"
            return ("OK", [(b"1 (UID %d BODY[HEADER] {%d}" % (uid, len(header)), header), b")"])
        if command == "SEARCH":
            criteria = args[1:]
            if criteria[:1] == ("UID",):
                found = [uid for uid in box if uid == int(criteria[1])]
            else:
                self.assertion(criteria[:2] == ("HEADER", "Message-ID") and criteria[3:] == ("DRAFT", "UNDELETED"))
                wanted = criteria[2].strip('"')
                found = [
                    uid for uid, item in box.items()
                    if wanted in str(BytesParser(policy=policy.default).parsebytes(item["raw"])["Message-ID"])
                    and rb"\Draft" in item["flags"] and rb"\Deleted" not in item["flags"]
                ]
            return ("OK", [b" ".join(str(uid).encode("ascii") for uid in found)])
        if command == "COPY":
            uid, folder = int(args[0]), args[1]
            if self.fail_copy or uid not in box:
                return ("NO", [b"Copy failed"])
            item = box[uid]
            copied = self.store_new(folder, {"flags": set(item["flags"]), "raw": item["raw"]})
            if self.copyuid:
                self.codes.setdefault("COPYUID", []).append(self.validity[folder] + b" %d %d" % (uid, copied))
            return ("OK", [None])
        if command == "STORE":
            if self.readonly:
                return ("NO", [b"Read-only"])
            uid, mode, flags = int(args[0]), args[1], args[2]
            changed = set(mail.imaplib.ParseFlags(b"FLAGS " + flags))
            if uid in box:
                box[uid]["flags"] = box[uid]["flags"] | changed if mode.startswith("+") else box[uid]["flags"] - changed
            return ("OK", [None])
        if command == "EXPUNGE":
            if self.fail_expunge:
                return ("NO", [b"Temporary failure"])
            uid = int(args[0])
            if uid in box and rb"\Deleted" in box[uid]["flags"] and not self.expunge_keeps:
                del box[uid]
            return ("OK", [None])
        raise AssertionError(f"Unexpected IMAP command {command}")

    @staticmethod
    def assertion(condition):
        if not condition:
            raise AssertionError("Unexpected IMAP search.")


def draft_bytes(to="buyer@example.com", subject="Fixture", body="First text", sender="contact@example.org",
                parent=None, message_id="<client-draft@example.org>"):
    message = mail.EmailMessage(policy=policy.SMTP)
    message["From"], message["To"], message["Subject"] = sender, to, subject
    message.set_content(body)
    if parent:
        message["In-Reply-To"] = message["References"] = parent
    message["Message-ID"] = message_id
    return message.as_bytes(policy=mail.DRAFT_WIRE_POLICY)


class UpdateDraftTests(unittest.TestCase):
    REF = "example:drafts:10:42"
    ARGS = {"to": "buyer@example.com", "subject": "Fixture", "body": "Revised text\nSecond line"}

    def server(self, *flags, raw=None, **options):
        flags = flags or (rb"\Draft",)
        server = FakeDraftsImap({42: FakeDraftsImap.message(raw or draft_bytes(), *flags)}, **options)
        context = MagicMock()
        context.__enter__.return_value = server
        self.connect = Mock(return_value=context)
        return server

    def update(self, **args):
        return mail.dispatch({"name": "update_draft", "arguments": {"draft": self.REF, **self.ARGS, **args}},
                             self.connect)

    def drafts(self, server):
        return server.folders['"Drafts"']

    def revision_id(self):
        return mail.compose_draft(None, **self.ARGS)[1]

    def changes(self, server):
        return [entry for entry in server.calls if entry[0] in ("COPY", "APPEND", "STORE", "EXPUNGE")]

    def assert_untouched(self, server):
        self.assertEqual(list(self.drafts(server)), [42])
        self.assertNotIn(rb"\Deleted", self.drafts(server)[42]["flags"])
        self.assertFalse([entry for entry in server.calls if entry[0] == "EXPUNGE"])

    def test_happy_path_appends_verifies_then_removes_only_the_old_uid(self):
        server = self.server(rb"\Draft", rb"\Seen")
        updated = self.update()

        self.assertEqual(updated["status"], "updated")
        self.assertEqual((updated["draft"], updated["replaced"]), ("example:drafts:10:100", self.REF))
        self.assertEqual(list(self.drafts(server)), [100])
        revision = self.drafts(server)[100]
        self.assertEqual(revision["flags"], {rb"\Draft"})
        message = BytesParser(policy=policy.default).parsebytes(revision["raw"])
        self.assertEqual((message["From"], message["To"], message["Message-ID"]),
                         ("contact@example.org", "buyer@example.com", updated["message_id"]))
        self.assertEqual(message.get_content().replace("\r\n", "\n").strip(), "Revised text\nSecond line")
        self.assertEqual([item["raw"] for item in server.folders['"Trash"'].values()], [draft_bytes()])
        names = [entry[0] for entry in server.calls]
        self.assertLess(names.index("COPY"), names.index("APPEND"))
        self.assertLess(names.index("APPEND"), names.index("STORE"))
        self.assertEqual([entry for entry in server.calls if entry[0] == "COPY"], [("COPY", "42", '"Trash"')])
        self.assertEqual([entry for entry in server.calls if entry[0] in ("STORE", "EXPUNGE")], [
            ("STORE", "42", "+FLAGS.SILENT", rb"(\Deleted)"),
            ("EXPUNGE", "42"),
        ])
        self.assertTrue(all(entry[1] == '"Drafts"' for entry in server.calls if entry[0] in ("SELECT", "APPEND")))

        again = self.update(draft=updated["draft"])
        self.assertEqual(again["status"], "unchanged")
        with self.assertRaisesRegex(mail.MailError, "no longer in Drafts"):
            self.update()

    def test_alias_reply_revision_keeps_alias_rules_sender_and_thread(self):
        original = (b"To: Example Net <contact@example.net>\r\nFrom: Example Net <contact@example.net>\r\n"
                    b"Reply-To: Buyer <buyer@example.com>\r\nMessage-ID: <form@example.net>\r\n\r\n")
        raw = draft_bytes(sender="contact@example.net", parent="<form@example.net>")
        server = self.server(raw=raw)
        server.folders["INBOX"][2] = FakeDraftsImap.message(original)
        reply = {"reply_to": "example:10:2", "from_address": "contact@example.net"}

        with self.assertRaisesRegex(mail.MailError, "From address"):
            self.update(reply_to="example:10:2")
        with self.assertRaises(mail.MailError):
            self.update(from_address="contact@example.net")
        with self.assertRaisesRegex(mail.MailError, "reply address"):
            self.update(**reply, to="other@example.com")
        self.assert_untouched(server)

        updated = self.update(**reply)
        self.assertEqual((updated["status"], updated["from"]), ("updated", "contact@example.net"))
        message = BytesParser(policy=policy.default).parsebytes(self.drafts(server)[100]["raw"])
        self.assertEqual((message["From"], message["In-Reply-To"]), ("contact@example.net", "<form@example.net>"))
        self.assertTrue(updated["message_id"].endswith("@example.net>"))

        server = self.server(raw=draft_bytes(parent="<form@example.net>"))
        with self.assertRaisesRegex(mail.MailError, "same message"):
            self.update()
        self.assert_untouched(server)

    def test_non_draft_or_deleted_target_is_refused(self):
        for flags in ((rb"\Seen",), (rb"\Draft", rb"\Deleted")):
            with self.subTest(flags=flags):
                server = self.server(*flags)
                with self.assertRaisesRegex(mail.MailError, "Draft flag"):
                    self.update()
                self.assertFalse([entry for entry in server.calls if entry[0] in ("APPEND", "STORE", "EXPUNGE")])

    def test_inbox_sent_and_other_mailbox_targets_are_refused_before_login(self):
        self.server()
        for ref in ("10:42", "example:10:42", "example:sent:10:42", "example:inbox:10:42", "alpha:drafts:10:42", "example:drafts:0:42"):
            with self.subTest(ref=ref), self.assertRaises(mail.MailError):
                self.update(draft=ref)
        self.connect.assert_not_called()

    def test_uidvalidity_mismatch_is_refused(self):
        server = self.server()
        with self.assertRaisesRegex(mail.MailError, "folder changed"):
            self.update(draft="example:drafts:11:42")
        self.assertFalse([entry for entry in server.calls if entry[0] in ("FETCH", "APPEND", "STORE")])
        self.assert_untouched(server)

    def test_append_failure_or_unconfirmed_revision_leaves_old_draft_untouched(self):
        server = self.server()
        server.fail_append = True
        with self.assertRaises(mail.MailError):
            self.update()
        self.assert_untouched(server)
        self.assertFalse([entry for entry in server.calls if entry[0] == "STORE"])

        server = self.server()
        server.after_append = lambda imap: imap.folders['"Drafts"'].pop(100)
        with self.assertRaisesRegex(mail.MailError, "did not confirm"):
            self.update()
        self.assert_untouched(server)

    def test_draft_changed_during_revision_keeps_both_versions(self):
        server = self.server()
        server.after_append = lambda imap: imap.folders['"Drafts"'][42]["flags"].add(rb"\Seen")
        kept = self.update()
        self.assertEqual((kept["status"], kept["previous"], kept["draft"]),
                         ("saved_previous_kept", self.REF, "example:drafts:10:100"))
        self.assertEqual(sorted(self.drafts(server)), [42, 100])
        self.assertFalse([entry for entry in server.calls if entry[0] == "STORE"])

    def test_failed_removal_is_rolled_back_and_retry_does_not_append_twice(self):
        server = self.server()
        server.fail_expunge = True
        with self.assertRaisesRegex(mail.MailError, "did not remove the previous version"):
            self.update()
        self.assertEqual(sorted(self.drafts(server)), [42, 100])
        self.assertNotIn(rb"\Deleted", self.drafts(server)[42]["flags"])

        server.fail_expunge = False
        self.assertEqual(self.update()["draft"], "example:drafts:10:100")
        self.assertEqual(list(self.drafts(server)), [100])
        self.assertEqual(len([entry for entry in server.calls if entry[0] == "APPEND"]), 1)

    def test_old_uid_still_present_after_expunge_clears_deleted_so_retry_works(self):
        server = self.server()
        server.expunge_keeps = True
        with self.assertRaisesRegex(mail.MailError, "did not remove the previous version"):
            self.update()
        self.assertEqual(sorted(self.drafts(server)), [42, 100])
        self.assertEqual(self.drafts(server)[42]["flags"], {rb"\Draft"})
        self.assertEqual(server.calls[-1], ("STORE", "42", "-FLAGS.SILENT", rb"(\Deleted)"))

        server.expunge_keeps = False
        self.assertEqual(self.update()["status"], "updated")
        self.assertEqual(list(self.drafts(server)), [100])

    def test_old_draft_gone_after_append_reports_saved_with_note(self):
        server = self.server()
        server.after_append = lambda imap: imap.folders['"Drafts"'].pop(42)
        saved = self.update()
        self.assertEqual((saved["status"], saved["draft"], saved["previous"]),
                         ("saved_previous_missing", "example:drafts:10:100", self.REF))
        self.assertIn("Check Drafts and Sent", saved["note"])
        self.assertEqual(list(self.drafts(server)), [100])
        self.assertFalse([entry for entry in server.calls if entry[0] in ("STORE", "EXPUNGE")])

    def test_missing_trash_or_failed_copy_refuses_before_any_change(self):
        for option in ("trash", "fail_copy", "copyuid"):
            with self.subTest(option=option):
                server = self.server()
                setattr(server, option, option == "fail_copy")
                with self.assertRaises(mail.MailError):
                    self.update()
                self.assert_untouched(server)
                self.assertFalse([entry for entry in self.changes(server) if entry[0] != "COPY"])
                if option != "copyuid":  # An unconfirmed copy may exist in Trash; Drafts is unchanged.
                    self.assertFalse(server.folders['"Trash"'])

    def test_append_without_appenduid_is_not_trusted(self):
        server = self.server()
        server.appenduid = False
        with self.assertRaisesRegex(mail.MailError, "did not confirm"):
            self.update()
        self.assertIn(42, self.drafts(server))
        self.assertFalse([entry for entry in server.calls if entry[0] in ("STORE", "EXPUNGE")])

    def test_same_message_id_with_different_content_is_not_trusted(self):
        other = draft_bytes(body="The owner edited this in their mail client", message_id=self.revision_id())
        server = self.server()
        self.drafts(server)[43] = FakeDraftsImap.message(other, rb"\Draft")
        with self.assertRaisesRegex(mail.MailError, "different content"):
            self.update()
        self.assertEqual(sorted(self.drafts(server)), [42, 43])
        self.assertFalse(self.changes(server))

        server = self.server(raw=draft_bytes(body="The owner edited this in their mail client", message_id=self.revision_id()))
        updated = self.update()
        self.assertEqual(updated["status"], "updated")
        self.assertEqual(list(self.drafts(server)), [100])
        self.assertEqual(len(server.folders['"Trash"']), 1)

    def test_allowlist_still_refuses_other_deletes(self):
        server = self.server()
        attempts = [
            {"name": name, "arguments": {"message": "example:drafts:10:42"}}
            for name in ("delete", "delete_draft", "expunge", "EXPUNGE", "move", "store")
        ]
        attempts += [
            {"name": "update_draft", "arguments": {"draft": self.REF, **self.ARGS, "flag": r"\Deleted"}},
            {"name": "update_draft", "arguments": {"draft": self.REF, **self.ARGS, "folder": "INBOX"}},
            {"name": "update_draft", "arguments": {"draft": f"{self.REF}\r\nUID EXPUNGE 1:*", **self.ARGS}},
            {"name": "update_draft", "arguments": {"draft": self.REF, "to": "a@example.com"}},
            {"name": "set_read", "arguments": {"message": self.REF, "read": True, "flag": r"\Deleted"}},
        ]
        for request in attempts:
            with self.subTest(request=request), self.assertRaises(mail.MailError):
                mail.dispatch(request, self.connect)
        self.connect.assert_not_called()
        for name, args in (("read_message", {"message": "example:trash:20:1"}),
                           ("set_read", {"message": "example:trash:20:1", "read": True}),
                           ("search_drafts", {"field": "to", "query": "a@example.com", "before": "example:trash:20:2"})):
            with self.subTest(name=name), self.assertRaises(mail.MailError):
                mail.dispatch({"name": name, "arguments": args}, self.connect)
        self.connect.assert_not_called()
        for flag in (rb"\Deleted", rb"\deleted"):
            with self.subTest(flag=flag), self.assertRaisesRegex(mail.MailError, "not supported"):
                mail.store_flag(server, "42", flag, True, {rb"\deleted", rb"\*"})
        for key in MAILBOXES:
            with self.subTest(key=key), patch.object(mail, "MAILBOX", MAILBOXES[key]):
                tools = {spec["name"]: spec for spec in mail.mcp_request({"method": "tools/list"})["tools"]}
                self.assertTrue(tools["update_draft"]["annotations"]["destructiveHint"])
                self.assertEqual("from_address" in tools["update_draft"]["inputSchema"]["properties"], key == "example")
                self.assertEqual([name for name, spec in tools.items() if spec["annotations"]["destructiveHint"]],
                                 ["update_draft"])

        server = self.server(capabilities=b"IMAP4rev1 MOVE")
        with self.assertRaisesRegex(mail.MailError, "single-message removal"):
            self.update()
        self.assertFalse([entry for entry in server.calls if entry[0] in ("SELECT", "APPEND", "STORE")])


def wire_items(*files):
    """Attachments as the MCP client sends them to the broker socket."""
    return [{"filename": name, "data": base64.b64encode(data).decode("ascii")} for name, data in files]


def parse(raw):
    return BytesParser(policy=policy.default).parsebytes(raw)


def files_of(raw):
    """(filename, content type, decoded bytes) of each attachment in a stored draft."""
    return [(part.get_filename(), part.get_content_type(), part.get_payload(decode=True))
            for part in parse(raw).iter_attachments()]


class FakeBrokerSocket:
    """Captures the client's request line and answers like the broker."""

    sent = []

    def __init__(self, *args):
        self.buffer = io.BytesIO()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def settimeout(self, value):
        FakeBrokerSocket.timeout = value

    def connect(self, path):
        pass

    def makefile(self, mode):
        socket = self

        class Stream(io.BytesIO):
            def write(self, data):
                socket.buffer.write(data)

            def readline(self, limit):
                FakeBrokerSocket.sent.append(json.loads(socket.buffer.getvalue()))
                return b'{"data": {"status": "saved"}}\n'

        return Stream()


class AttachmentClientTests(unittest.TestCase):
    """The stdio client reads files from the outbox only; the broker only sees their bytes."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.home, self.outbox = root / "home", root / "home" / "mail-outbox"
        for folder in (self.home / "docs", self.home / ".ssh", self.outbox / "thread" / "sub"):
            folder.mkdir(parents=True)
        self.outbox.chmod(0o700)
        patcher = patch.object(mail, "OUTBOX", self.outbox)
        patcher.start()
        self.addCleanup(patcher.stop)

    def file(self, path, data=b"%PDF-1.7 fixture"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return str(path)

    def test_client_sends_outbox_file_contents_not_paths(self):
        offer = self.file(self.outbox / "offer.pdf")
        nested = self.file(self.outbox / "thread" / "sub" / "notes.txt", b"plain notes")
        FakeBrokerSocket.sent.clear()
        args = {"to": "buyer@example.com", "subject": "Offer", "body": "See attached.",
                "attachments": [offer, nested]}
        with patch.object(mail.socket, "socket", FakeBrokerSocket), \
                patch.object(mail, "broker_socket", lambda path: path):
            reply = mail.mcp_request({"method": "tools/call", "params": {"name": "save_draft", "arguments": args}})
        self.assertFalse(reply["isError"])
        [request] = FakeBrokerSocket.sent
        self.assertEqual(request["arguments"]["attachments"], wire_items(
            ("offer.pdf", b"%PDF-1.7 fixture"), ("notes.txt", b"plain notes")))
        self.assertNotIn(self.tmp.name, json.dumps(request))
        self.assertEqual(FakeBrokerSocket.timeout, mail.DRAFT_CALL_TIMEOUT)
        tools = mail.tool_specs()
        self.assertIn(f"{self.outbox}/", tools["save_draft"]["inputSchema"]["properties"]
                      ["attachments"]["description"])

    def test_refuses_paths_outside_the_outbox(self):
        cases = {
            "Copy the file into": [self.file(self.home / "docs" / "offer.pdf"), "/etc/hostname",
                                   "/proc/self/environ", "/tmp/offer.pdf", str(self.outbox),
                                   str(self.outbox) + "-other/offer.pdf"],
            "Hidden": [self.file(self.outbox / ".env"), self.file(self.outbox / ".git" / "config"),
                       self.file(self.outbox / "thread" / ".hidden.pdf"),
                       f"{self.outbox}/../docs/offer.pdf", f"{self.outbox}/thread/../../docs/offer.pdf"],
            "absolute path": ["", "/tmp/a\x00b", 7],
        }
        for message, paths in cases.items():
            for path in paths:
                with self.subTest(path=path), self.assertRaisesRegex(mail.MailError, message):
                    mail.load_attachments([path])
        with self.assertRaisesRegex(mail.MailError, "Copy the file into"):
            mail.load_attachments(["mail-outbox/offer.pdf"])

    def test_links_into_the_outbox_are_refused(self):
        secret = self.file(self.home / ".ssh" / "id_ed25519", b"PRIVATE KEY")
        (self.outbox / "key.pdf").symlink_to(secret)
        (self.outbox / "ssh").symlink_to(self.home / ".ssh")
        os.link(secret, self.outbox / "hardlinked.pdf")
        for path, message in ((self.outbox / "key.pdf", "a link"), (self.outbox / "ssh" / "id_ed25519", "a link"),
                              (self.outbox / "hardlinked.pdf", "rather than linking")):
            with self.subTest(path=path), self.assertRaisesRegex(mail.MailError, message):
                mail.load_attachments([str(path)])

    def test_parent_swapped_for_a_link_while_walking_is_refused(self):
        self.file(self.outbox / "thread" / "sub" / "id_ed25519", b"decoy")
        self.file(self.home / ".ssh" / "id_ed25519", b"PRIVATE KEY")
        real_open = os.open

        def racing_open(path, flags, mode=0o777, *, dir_fd=None):
            if path == "thread" and dir_fd is not None:
                # Between the agent's check and the open, the folder becomes a link to ~/.ssh.
                (self.outbox / "thread").rename(self.outbox / "thread-old")
                (self.outbox / "thread").symlink_to(self.home / ".ssh")
            return real_open(path, flags, mode, dir_fd=dir_fd)

        with patch.object(mail.os, "open", racing_open), self.assertRaisesRegex(mail.MailError, "a link"):
            mail.load_attachments([str(self.outbox / "thread" / "id_ed25519")])

    def test_opened_file_must_still_be_inside_the_outbox(self):
        path = self.file(self.outbox / "offer.pdf")
        real_readlink = os.readlink

        def moved(link):
            # As if the file had been renamed out of the outbox after it was opened.
            target = real_readlink(link)
            return str(self.home / ".ssh" / "offer.pdf") if target.endswith("/offer.pdf") else target

        with patch.object(mail.os, "readlink", moved), self.assertRaisesRegex(mail.MailError, "left"):
            mail.load_attachments([path])
        self.assertEqual(len(mail.load_attachments([path])), 1)

    def test_outbox_itself_must_be_a_private_folder(self):
        path = self.file(self.outbox / "offer.pdf")
        self.outbox.chmod(0o755)
        with self.assertRaisesRegex(mail.MailError, "mode 0700"):
            mail.load_attachments([path])
        self.outbox.chmod(0o700)
        self.outbox.rename(self.home / "real-outbox")
        self.outbox.symlink_to(self.home / "real-outbox")
        with self.assertRaisesRegex(mail.MailError, "missing or is a link"):
            mail.load_attachments([path])

    def test_refuses_directories_fifos_and_missing_files(self):
        fifo = self.outbox / "pipe.pdf"
        os.mkfifo(fifo)
        for path, message in ((self.outbox / "thread", "regular files"), (fifo, "regular files"),
                              (self.outbox / "missing.pdf", "not found")):
            with self.subTest(path=path), self.assertRaisesRegex(mail.MailError, message):
                mail.load_attachments([str(path)])

    def test_count_and_total_size_limits_on_the_client(self):
        paths = [self.file(self.outbox / f"{index}.pdf", b"x" * 400) for index in range(11)]
        with self.assertRaisesRegex(mail.MailError, "at most 10"):
            mail.load_attachments(paths)
        self.assertEqual(len(mail.load_attachments(paths[:10])), 10)
        with patch.object(mail, "ATTACHMENT_BYTES_LIMIT", 1000):
            self.assertEqual(len(mail.load_attachments(paths[:2])), 2)
            with self.assertRaisesRegex(mail.MailError, "total at most"):
                mail.load_attachments(paths[:3])
            big = self.file(self.outbox / "big.pdf", b"x" * 1001)
            with self.assertRaisesRegex(mail.MailError, "total at most"):
                mail.load_attachments([big])
        with self.assertRaises(mail.MailError):
            mail.load_attachments(paths[0])

    def test_filenames_are_cleaned_and_typed_by_extension(self):
        cases = {
            "räkning nr 5.pdf": ("räkning nr 5.pdf", "application/pdf"),
            "a:b*c?.docx": ("a_b_c_.docx",
                            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
            "spoof‮fdp.exe": ("spoof_fdp.exe", "application/octet-stream"),
            "forwarded.eml": ("forwarded.eml", "application/octet-stream"),
            "backup.tar.gz": ("backup.tar.gz", "application/octet-stream"),
            "README": ("README", "application/octet-stream"),
            "notes.txt": ("notes.txt", "text/plain"),
            "  tab\there  .pdf ": ("tab_here .pdf", "application/pdf"),
        }
        for raw_name, (clean, content_type) in cases.items():
            with self.subTest(name=raw_name):
                self.assertEqual(mail.clean_filename(raw_name), clean)
                self.assertEqual(mail.clean_filename(clean), clean)
                self.assertEqual(mail.guess_content_type(clean), content_type)
        for long in ("ö" * 200 + ".pdf", "é" * 300 + ".pdf", "x" * 400 + ".verylongextension-over-20"):
            with self.subTest(long=long[:12]):
                cleaned = mail.clean_filename(long)
                self.assertLessEqual(len(cleaned.encode("utf-8")), mail.FILENAME_BYTES)
                self.assertEqual(mail.clean_filename(cleaned), cleaned)
        self.assertTrue(mail.clean_filename("ö" * 200 + ".pdf").endswith(".pdf"))
        self.assertEqual(mail.clean_filename("..."), "attachment")

    def test_long_filenames_stay_cheap(self):
        started = time.monotonic()
        cleaned = mail.clean_filename("ö" * 400_000 + ".pdf")
        self.assertLessEqual(len(cleaned.encode("utf-8")), mail.FILENAME_BYTES)
        with self.assertRaisesRegex(mail.MailError, "filename"):
            mail.decode_attachments([{"filename": "a" * 400_000, "data": ""}])
        with self.assertRaisesRegex(mail.MailError, "filename"):
            mail.decode_attachments([{"filename": "a" * (mail.FILENAME_INPUT_LIMIT + 1), "data": ""}])
        self.assertLess(time.monotonic() - started, 0.5)

    def test_long_line_of_json_structure_is_refused_before_parsing(self):
        line = b"[" + b"{}," * ((mail.BROKER_REQUEST_LIMIT - 100) // 3) + b"{}]\n"
        connect = Mock()
        started = time.monotonic()
        with patch.object(mail.json, "loads", side_effect=AssertionError("parsed")):
            reply = serve_bytes([line], connect)
        reply = json.loads(reply)
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn("protocol limit", reply["error"])
        connect.assert_not_called()
        # A normal-sized line with the same structure is parsed as before.
        small = io.BytesIO(b"[" + b"{}," * 1000 + b"{}]\n")
        self.assertEqual(len(mail.read_line(small, mail.BROKER_REQUEST_LIMIT, mail.REQUEST_LIMIT)), 1001)

    def test_trickling_client_cannot_hold_the_broker(self):
        connect = Mock()
        chunks = [b'{"name":'] + [b" "] * 60
        started = time.monotonic()
        with patch.object(mail, "REQUEST_DEADLINE", 0.5), patch.object(mail, "READ_TIMEOUT", 0.3):
            serve_bytes(chunks, connect, pause=0.05)
        # Each byte came well within READ_TIMEOUT, but the whole line missed the deadline.
        self.assertLess(time.monotonic() - started, 2)
        connect.assert_not_called()

    def test_request_in_pieces_within_the_deadline_is_served(self):
        connect = Mock()
        reply = serve_bytes([b'{"name":"send",', b'"arguments":{}}\n'], connect, pause=0.2)
        self.assertEqual(json.loads(reply), {"error": "Unsupported mail operation."})
        connect.assert_not_called()

    def test_client_checks_the_broker_socket_before_connecting(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        folder.chmod(0o755)
        path = folder / "broker.sock"
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(str(path))
        path.chmod(0o660)
        mine = (0, os.getuid())
        with patch.object(mail, "SOCKET_OWNERS", mine):
            self.assertEqual(mail.broker_socket(str(path), top=folder), str(path))
            (folder / "link").symlink_to(folder)
            self.assertEqual(mail.broker_socket(str(folder / "link" / "broker.sock"), top=folder), str(path))
            path.chmod(0o662)
            with self.assertRaisesRegex(mail.MailError, "socket owned by root"):
                mail.broker_socket(str(path), top=folder)
            path.chmod(0o660)
            for mode in (0o777, 0o775, 0o1777):
                folder.chmod(mode)
                with self.subTest(mode=oct(mode)), self.assertRaisesRegex(mail.MailError, "not writable by others"):
                    mail.broker_socket(str(path), top=folder)
            folder.chmod(0o755)
            (folder / "file.sock").write_text("")
            with self.assertRaisesRegex(mail.MailError, "socket owned by root"):
                mail.broker_socket(str(folder / "file.sock"), top=folder)
            with self.assertRaises(FileNotFoundError):
                mail.broker_socket(str(folder / "missing.sock"), top=folder)
            temproot = Path(tempfile.gettempdir()).resolve()
            if os.stat(temproot).st_mode & 0o002:
                # Checked all the way up: a world-writable temp folder is refused.
                with self.assertRaisesRegex(mail.MailError, "not writable by others"):
                    mail.broker_socket(str(path))
        if os.getuid() != 0:
            with self.assertRaisesRegex(mail.MailError, "socket owned by root"):
                mail.broker_socket(str(path), top=folder)
            with patch.object(mail, "MAILBOX", mail.MAILBOX._replace(socket=str(path))):
                result = mail.mcp_request({"method": "tools/call", "params": {"name": "list_inbox"}})
            self.assertTrue(result["isError"])
            self.assertIn("owned by root", result["content"][0]["text"])


class AttachmentDraftTests(unittest.TestCase):
    """save_draft builds one multipart/mixed draft from the client's bytes."""

    setUp = MailBoundaryTests.setUp
    run_tool = MailBoundaryTests.run_tool

    def save(self, *files, **args):
        self.imap.list.return_value = ("OK", [b'(\\HasNoChildren \\Drafts) "/" "Drafts"'])
        self.imap.uid.return_value = ("OK", [b""])
        self.imap.append.return_value = ("OK", [b"saved"])
        args = {"to": "buyer@example.com", "subject": "Offer", "body": "See attached.", **args}
        saved = self.run_tool("save_draft", **args, attachments=wire_items(*files))
        return saved, self.imap.append.call_args.args

    def test_one_attachment_makes_a_multipart_draft(self):
        saved, (folder, flags, _, payload) = self.save(("offer.pdf", b"%PDF-1.7\x00\xff binary"))
        self.assertEqual((folder, flags), ('"Drafts"', r"(\Draft)"))
        message = parse(payload)
        self.assertEqual((message.get_content_type(), message["From"], message["Message-ID"]),
                         ("multipart/mixed", "contact@example.org", saved["message_id"]))
        body, attachment = message.iter_parts()
        self.assertEqual((body.get_content_type(), body.get_content().strip()), ("text/plain", "See attached."))
        self.assertEqual((attachment.get_content_disposition(), attachment["Content-Transfer-Encoding"]),
                         ("attachment", "base64"))
        self.assertIn(b'Content-Type: application/pdf; name="offer.pdf"\r\n', payload)
        self.assertIn(b'Content-Disposition: attachment; filename="offer.pdf"\r\n', payload)
        self.assertEqual(files_of(payload), [("offer.pdf", "application/pdf", b"%PDF-1.7\x00\xff binary")])
        self.assertEqual(saved["attachments"], [{"filename": "offer.pdf", "content_type": "application/pdf",
                                                 "size": 17}])
        self.assertEqual(mail.draft_content(payload)[-1][0][:3], ("offer.pdf", "application/pdf", "attachment"))
        self.assertTrue(all(len(line) <= 76 for line in payload.split(b"\r\n\r\n", 2)[2].split(b"\r\n")
                            if not line.startswith(b"Content-")))
        self.assertNotIn(b"\n", payload.replace(b"\r\n", b""))

    def test_several_attachments_and_non_ascii_filenames(self):
        files = [("räkning nr 5.pdf", b"%PDF one"), ("Översikt 2026 med ett mycket långt filnamn för test.xlsx",
                                                     os.urandom(5000)),
                 ("notes.txt", "Hej då\n".encode("utf-8"))]
        saved, (_, _, _, payload) = self.save(*files)
        self.assertEqual([(name, data) for name, _, data in files_of(payload)], files)
        self.assertEqual([item["content_type"] for item in saved["attachments"]], [
            "application/pdf", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "text/plain"])
        # RFC 2231 for standard parsers, plus an RFC 2047 name= for clients that read only name=.
        self.assertIn(b"filename*=utf-8''r%C3%A4kning%20nr%205.pdf\r\n", payload)
        type_lines = [line.decode("ascii") for line in payload.split(b"\r\n") if b'; name="' in line]
        self.assertEqual(type_lines[0][:47], 'Content-Type: application/pdf; name="=?utf-8?b?')
        for line, (name, _) in zip(type_lines, files):
            encoded = line.split('; name="', 1)[1].removesuffix('"')
            self.assertEqual(str(make_header(decode_header(encoded))), name)
        self.assertTrue(all(len(line) <= 998 for line in payload.split(b"\r\n")))

    def test_alias_reply_with_attachment_keeps_alias_and_thread_rules(self):
        raw = (b"To: Example Net <contact@example.net>\r\nFrom: Example Net <contact@example.net>\r\n"
               b"Reply-To: Buyer <buyer@example.com>\r\nMessage-ID: <form@example.net>\r\n\r\n")
        self.imap.list.return_value = ("OK", [b'(\\HasNoChildren \\Drafts) "/" "Drafts"'])
        self.imap.uid.side_effect = [("OK", [(b"1 (UID 2 BODY[HEADER] {106}", raw)]), ("OK", [b""])]
        self.imap.append.return_value = ("OK", [b"saved"])
        saved = self.run_tool("save_draft", to="buyer@example.com", subject="Re: Fixture", body="Reply text",
                              from_address="contact@example.net", reply_to="example:10:2",
                              attachments=wire_items(("quote.pdf", b"%PDF")))
        message = parse(self.imap.append.call_args.args[3])
        self.assertEqual((message["From"], message["In-Reply-To"], message["References"]),
                         ("contact@example.net", "<form@example.net>", "<form@example.net>"))
        self.assertTrue(saved["message_id"].endswith("@example.net>"))
        self.assertEqual(files_of(self.imap.append.call_args.args[3]), [("quote.pdf", "application/pdf", b"%PDF")])
        with self.assertRaises(mail.MailError):
            self.run_tool("save_draft", to="buyer@example.com", subject="Re: Fixture", body="Reply text",
                          from_address="contact@example.net", attachments=wire_items(("quote.pdf", b"%PDF")))

    def test_full_size_limits_fit_the_socket_and_readback_limits(self):
        name = "ö" * 70 + ".pdf"  # About 150 UTF-8 bytes, the longest cleaned name.
        sizes = [mail.ATTACHMENT_BYTES_LIMIT // 10] * 9
        sizes.append(mail.ATTACHMENT_BYTES_LIMIT - sum(sizes))
        files = [(f"{index}{name}", os.urandom(size)) for index, size in enumerate(sizes)]
        body = '\x01€",[{' * (mail.TEXT_LIMIT // 6)
        request = {"name": "save_draft", "arguments": {"to": "buyer@example.com", "subject": "ö" * 240,
                                                       "body": body, "attachments": wire_items(*files)}}
        stream = io.BytesIO()
        mail.write_line(stream, request)
        self.assertLessEqual(len(stream.getvalue()), mail.BROKER_REQUEST_LIMIT)
        stream.seek(0)
        received = mail.read_line(stream, mail.BROKER_REQUEST_LIMIT, mail.REQUEST_LIMIT)
        attachments = mail.decode_attachments(received["arguments"]["attachments"])
        with self.assertRaisesRegex(mail.MailError, "total at most"):
            mail.decode_attachments(received["arguments"]["attachments"][:-1]
                                    + wire_items(("last.pdf", b"x" * (sizes[-1] + 1))))
        wire = mail.compose_draft(None, "buyer@example.com", "ö" * 240, body, attachments=attachments)[0]
        self.assertLess(len(wire), mail.DRAFT_BYTES_LIMIT)
        content = mail.draft_content(wire)
        self.assertEqual(len(content[-1]), 10)
        self.assertTrue(all(len(line) <= 998 for line in wire.split(b"\r\n")))

    def test_attachment_drafts_deduplicate_by_content(self):
        files = (("offer.pdf", b"%PDF one"), ("terms.pdf", b"%PDF two"))
        first, _ = self.save(*files)
        self.imap.uid.return_value = ("OK", [b"42"])
        again = self.run_tool("save_draft", to="buyer@example.com", subject="Offer", body="See attached.",
                              attachments=wire_items(*files))
        self.assertEqual((again["status"], again["message_id"]), ("already_saved", first["message_id"]))
        self.assertEqual(self.imap.append.call_count, 1)
        changed = mail.compose_draft(None, "buyer@example.com", "Offer", "See attached.",
                                     attachments=mail.decode_attachments(wire_items(files[0], ("terms.pdf", b"x"))))
        plain = mail.compose_draft(None, "buyer@example.com", "Offer", "See attached.")
        self.assertEqual(len({first["message_id"], changed[1], plain[1]}), 3)

    def test_plain_draft_message_ids_are_stable(self):
        # Pinned, so a code change cannot silently break deduplication of drafts already saved.
        digest = "cb121fec9f1c7847a886e7329587499f6fafc58690c8a33b0c50e7245a6b339a"
        self.assertEqual(mail.compose_draft(None, "test@example.com", "Fixture", "Reply text")[1],
                         f"<mcp-draft-{digest}@example.org>")
        wire = mail.compose_draft(None, "test@example.com", "Fixture", "Reply text")[0]
        self.assertEqual(parse(wire).get_content_type(), "text/plain")
        # id_prefix changes only the visible prefix of a plain draft's Message-ID.
        with patch.object(mail, "ID_PREFIX", "custom"):
            self.assertEqual(mail.compose_draft(None, "test@example.com", "Fixture", "Reply text")[1],
                             f"<custom-draft-{digest}@example.org>")
            wire = mail.compose_draft(None, "buyer@example.com", "Offer", "See attached.",
                                      attachments=mail.decode_attachments(wire_items(("a.pdf", b"x"))))[0]
            self.assertTrue(parse(wire).get_boundary().startswith("custom-mixed-"))

    def test_broker_refuses_paths_bad_names_bad_content_and_limits_before_login(self):
        base = {"to": "buyer@example.com", "subject": "a", "body": "b"}
        good = wire_items(("a.pdf", b"x"))[0]
        attempts = [
            ["/home/agent/.ssh/id_ed25519"],
            [{"path": "/etc/passwd"}],
            [{**good, "path": "/etc/passwd"}],
            [{"filename": ".env", "data": good["data"]}],
            [{"filename": "../a.pdf", "data": good["data"]}],
            [{"filename": "a/b.pdf", "data": good["data"]}],
            [{"filename": "a.pdf", "data": "not base64!"}],
            [{"filename": "a.pdf", "data": "YQ==\n"}],
            [good] * 11,
            "a.pdf",
        ]
        for attachments in attempts:
            with self.subTest(attachments=str(attachments)[:80]), self.assertRaises(mail.MailError):
                self.run_tool("save_draft", **base, attachments=attachments)
        with patch.object(mail, "ATTACHMENT_BYTES_LIMIT", 1000):
            with self.assertRaisesRegex(mail.MailError, "total at most"):
                self.run_tool("save_draft", **base, attachments=wire_items(("a.pdf", b"x" * 600),
                                                                          ("b.pdf", b"x" * 401)))
            with self.assertRaisesRegex(mail.MailError, "total at most"):
                self.run_tool("save_draft", **base, attachments=wire_items(("a.pdf", b"x" * 2000)))
        with self.assertRaises(mail.MailError):
            self.run_tool("save_draft", **base, keep_attachments=True)
        self.connect.assert_not_called()

    def test_schema_offers_attachments_on_draft_writes_only(self):
        for key in MAILBOXES:
            with self.subTest(key=key), patch.object(mail, "MAILBOX", MAILBOXES[key]):
                tools = {spec["name"]: spec for spec in mail.mcp_request({"method": "tools/list"})["tools"]}
                for name, spec in tools.items():
                    properties = spec["inputSchema"]["properties"]
                    self.assertEqual("attachments" in properties, name in mail.DRAFT_WRITES)
                    self.assertEqual("keep_attachments" in properties, name == "update_draft")
                self.assertEqual(tools["save_draft"]["inputSchema"]["properties"]["attachments"]["maxItems"], 10)
                self.assertEqual(mail.mcp_request({"method": "initialize"})["serverInfo"]["version"], sendless_mcp.__version__)


def client_draft(sender="contact@example.org", message_id="<client-draft@example.org>"):
    """A draft as a desktop mail client saves it: alternative body, inline image, two files."""
    return (
        f"From: {sender}\r\nTo: buyer@example.com\r\nSubject: Fixture\r\nMessage-ID: {message_id}\r\n"
        "MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=\"B\"\r\n\r\n"
        "--B\r\nContent-Type: multipart/related; boundary=\"B-rel\"\r\n\r\n"
        "--B-rel\r\nContent-Type: multipart/alternative; boundary=\"B-alt\"\r\n\r\n"
        "--B-alt\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nFirst text\r\n"
        "--B-alt\r\nContent-Type: text/html; charset=utf-8\r\n\r\n<p>First text<img src=\"cid:logo\"></p>\r\n"
        "--B-alt--\r\n"
        "--B-rel\r\nContent-Type: image/png\r\nContent-ID: <logo>\r\nContent-Disposition: inline\r\n"
        "Content-Transfer-Encoding: base64\r\n\r\niVBORw==\r\n"
        "--B-rel--\r\n"
        "--B\r\nContent-Type: application/pdf; name=\"=?utf-8?b?cuRrbmluZy5wZGY=?=\"\r\n"
        "Content-Disposition: attachment; filename*=utf-8''r%C3%A4kning.pdf\r\n"
        "Content-Transfer-Encoding: base64\r\n\r\nJVBERi0xLjcgb3du\r\n"
        "--B\r\nContent-Type: image/jpeg; name=\"photo.jpg\"\r\nContent-Transfer-Encoding: base64\r\n\r\n"
        "/9j/4AAQ\r\n"
        "--B--\r\n"
    ).encode("ascii")


class UpdateDraftAttachmentTests(unittest.TestCase):
    """update_draft keeps, replaces, adds or drops files, with the same verification."""

    REF, ARGS = UpdateDraftTests.REF, UpdateDraftTests.ARGS
    server, update, drafts = UpdateDraftTests.server, UpdateDraftTests.update, UpdateDraftTests.drafts
    changes, assert_untouched = UpdateDraftTests.changes, UpdateDraftTests.assert_untouched

    def ours(self, *files, body="First text"):
        attachments = mail.decode_attachments(wire_items(*files))
        return mail.compose_draft(None, "buyer@example.com", "Fixture", body, attachments=attachments)[0]

    def revision(self, server):
        [(uid, item)] = self.drafts(server).items()
        self.assertEqual(item["flags"], {rb"\Draft"})
        return item["raw"]

    def test_omitting_attachments_keeps_the_previous_files(self):
        old = self.ours(("offer.pdf", b"%PDF one"), ("Översikt.xlsx", b"PK sheet"))
        server = self.server(raw=old)
        updated = self.update()
        self.assertEqual(updated["status"], "updated")
        raw = self.revision(server)
        self.assertEqual(parse(raw).get_body(("plain",)).get_content().split(), ["Revised", "text", "Second", "line"])
        self.assertEqual(files_of(raw), files_of(old))
        self.assertEqual([item["filename"] for item in updated["attachments"]], ["offer.pdf", "Översikt.xlsx"])
        self.assertEqual([item["raw"] for item in server.folders['"Trash"'].values()], [old])
        self.assertEqual([entry for entry in server.calls if entry[0] in ("STORE", "EXPUNGE")], [
            ("STORE", "42", "+FLAGS.SILENT", rb"(\Deleted)"), ("EXPUNGE", "42")])
        self.assertEqual(self.update(draft=updated["draft"])["status"], "unchanged")

    def test_keeps_the_files_a_mail_client_shows_on_its_own_drafts(self):
        server = self.server(raw=client_draft())
        updated = self.update()
        self.assertEqual(updated["status"], "updated")
        self.assertEqual(files_of(self.revision(server)), [
            ("räkning.pdf", "application/pdf", b"%PDF-1.7 own"),
            ("photo.jpg", "image/jpeg", b"\xff\xd8\xff\xe0\x00\x10"),
        ])

    def test_attachments_list_replaces_and_empty_list_drops(self):
        old = self.ours(("offer.pdf", b"%PDF one"))
        server = self.server(raw=old)
        updated = self.update(attachments=wire_items(("offer-v2.pdf", b"%PDF two")))
        self.assertEqual(files_of(self.revision(server)), [("offer-v2.pdf", "application/pdf", b"%PDF two")])

        server = self.server(raw=old)
        self.assertNotIn("attachments", self.update(attachments=[]))
        dropped = parse(self.revision(server))
        self.assertEqual((dropped.get_content_type(), list(dropped.iter_attachments())), ("text/plain", []))

        server = self.server(raw=old)
        self.update(keep_attachments=False)
        self.assertEqual(parse(self.revision(server)).get_content_type(), "text/plain")
        self.assertEqual(updated["status"], "updated")

    def test_keep_attachments_adds_files_without_duplicates(self):
        server = self.server(raw=self.ours(("offer.pdf", b"%PDF one")))
        updated = self.update(keep_attachments=True,
                              attachments=wire_items(("offer.pdf", b"%PDF one"), ("terms.pdf", b"%PDF terms")))
        self.assertEqual([(name, data) for name, _, data in files_of(self.revision(server))],
                         [("offer.pdf", b"%PDF one"), ("terms.pdf", b"%PDF terms")])
        self.assertEqual(len(updated["attachments"]), 2)

    def test_plain_previous_draft_gains_attachments(self):
        server = self.server()
        self.update(attachments=wire_items(("offer.pdf", b"%PDF one")))
        self.assertEqual(files_of(self.revision(server)), [("offer.pdf", "application/pdf", b"%PDF one")])
        self.assertEqual(len(server.folders['"Trash"']), 1)

    def test_kept_and_new_files_share_the_limits(self):
        old = self.ours(*[(f"{index}.pdf", b"x") for index in range(8)])
        server = self.server(raw=old)
        with self.assertRaisesRegex(mail.MailError, "at most 10"):
            self.update(keep_attachments=True, attachments=wire_items(*[(f"new{index}.pdf", b"y") for index in range(3)]))
        self.assert_untouched(server)
        self.assertFalse(self.changes(server))
        with patch.object(mail, "ATTACHMENT_BYTES_LIMIT", 10):
            with self.assertRaisesRegex(mail.MailError, "total at most"):
                self.update(keep_attachments=True, attachments=wire_items(("big.pdf", b"z" * 5)))
        self.assert_untouched(server)

    def test_previous_draft_too_large_to_keep_is_refused_but_can_be_replaced(self):
        old = self.ours(("offer.pdf", b"%PDF one" * 100))
        server = self.server(raw=old)
        with patch.object(mail, "DRAFT_BYTES_LIMIT", len(old) - 1):
            with self.assertRaisesRegex(mail.MailError, "too large"):
                self.update()
            self.assert_untouched(server)
            self.assertFalse(self.changes(server))
        self.assertEqual(self.update(attachments=wire_items(("small.pdf", b"%PDF"))) ["status"], "updated")

    def test_stored_revision_must_match_every_attachment(self):
        def corrupt(new, old):
            def hook(imap):
                item = imap.folders['"Drafts"'][100]
                item["raw"] = item["raw"].replace(base64.b64encode(new), base64.b64encode(old))
            return hook

        for name, hook in (
            ("changed bytes", corrupt(b"%PDF two", b"%PDF owt")),
            ("missing part", lambda imap: imap.folders['"Drafts"'][100].update(
                raw=self.ours(body="Revised text\nSecond line"))),
            ("extra part", lambda imap: imap.folders['"Drafts"'][100].update(
                raw=self.ours(("offer-v2.pdf", b"%PDF two"), ("x.pdf", b"x"), body="Revised text\nSecond line"))),
        ):
            with self.subTest(name=name):
                server = self.server(raw=self.ours(("offer.pdf", b"%PDF one")))
                server.after_append = hook
                with self.assertRaisesRegex(mail.MailError, "did not confirm"):
                    self.update(attachments=wire_items(("offer-v2.pdf", b"%PDF two")))
                self.assertIn(42, self.drafts(server))
                self.assertNotIn(rb"\Deleted", self.drafts(server)[42]["flags"])
                self.assertFalse([entry for entry in server.calls if entry[0] in ("STORE", "EXPUNGE")])

    def test_multipart_revision_retry_and_message_id_collision_checks(self):
        server = self.server(raw=self.ours(("offer.pdf", b"%PDF one")))
        server.fail_expunge = True
        new = wire_items(("offer-v2.pdf", b"%PDF two"))
        with self.assertRaisesRegex(mail.MailError, "did not remove"):
            self.update(attachments=new)
        server.fail_expunge = False
        self.assertEqual(self.update(attachments=new)["status"], "updated")
        self.assertEqual(len([entry for entry in server.calls if entry[0] == "APPEND"]), 1)

        revision = self.ours(("offer-v2.pdf", b"%PDF two"), body="Revised text\nSecond line")
        message_id = parse(revision)["Message-ID"]
        other = client_draft(message_id=message_id)
        server = self.server()
        self.drafts(server)[43] = FakeDraftsImap.message(other, rb"\Draft")
        with self.assertRaisesRegex(mail.MailError, "different content"):
            self.update(attachments=new)
        self.assertFalse(self.changes(server))

    def test_mime_walk_rejects_malformed_multipart(self):
        good = self.ours(("offer.pdf", b"%PDF one"))
        self.assertIsNotNone(mail.draft_content(good))
        boundary = parse(good).get_boundary().encode("ascii")
        for raw in (good.replace(b"--" + boundary + b"--", b""), good.replace(b"base64", b"x-uuencode"),
                    good.replace(b"multipart/mixed", b"multipart/alternative")):
            with self.subTest(raw=raw[-60:]):
                self.assertIsNone(mail.draft_content(raw))
        leaves = mail.mime_leaves(client_draft(), 0, len(client_draft()))
        self.assertEqual([headers.get_content_type() for headers, _, _ in leaves],
                         ["text/plain", "text/html", "image/png", "application/pdf", "image/jpeg"])
