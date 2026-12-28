import base64
import io
import json
import re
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

# Three fixture mailboxes: one with reply and from aliases, two without.
FIXTURE = config.parse({
    "outbox": "/nonexistent/mail-outbox",
    "mailboxes": {
        "example": {
            "address": "contact@example.org",
            "imap_host": "imap.example.org",
            "reply_aliases": ["contact@example.net", "info@example.com", "team@example.org"],
            "from_aliases": ["sales@example.org", "tenders@example.com"],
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

    def test_from_alias_draft_needs_no_reply(self):
        self.imap.list.return_value = ("OK", [b'(\\HasNoChildren \\Drafts) "/" "Drafts"'])
        self.imap.uid.return_value = ("OK", [b""])
        self.imap.append.return_value = ("OK", [b"saved"])
        for sender in ("tenders@example.com", "contact@example.org"):
            with self.subTest(sender=sender):
                saved = self.run_tool("save_draft", to="supplier@example.com", subject="Quote request",
                                      body="Hello", from_address=sender)
                message = BytesParser(policy=policy.default).parsebytes(self.imap.append.call_args.args[3])
                self.assertEqual((message["From"], saved["from"]), (sender, sender))
                self.assertTrue(saved["message_id"].endswith("@" + sender.split("@")[1] + ">"))

    def test_from_alias_reply_skips_reply_alias_rules(self):
        raw = (b"To: contact@example.org, other@example.com\r\nCc: extra@example.com\r\n"
               b"From: buyer@example.com\r\nMessage-ID: <thread@example.com>\r\n\r\n")
        self.imap.list.return_value = ("OK", [b'(\\HasNoChildren \\Drafts) "/" "Drafts"'])
        self.imap.uid.side_effect = [("OK", [(b"1 (UID 2 BODY[HEADER] {120}", raw)]), ("OK", [b""])]
        self.imap.append.return_value = ("OK", [b"saved"])
        self.run_tool("save_draft", to="someone@example.com", subject="Re: Fixture", body="Reply text",
                      from_address="sales@example.org", reply_to="example:10:2")
        message = BytesParser(policy=policy.default).parsebytes(self.imap.append.call_args.args[3])
        self.assertEqual((message["From"], message["In-Reply-To"]), ("sales@example.org", "<thread@example.com>"))

    def test_unknown_from_address_names_the_choices(self):
        args = {"to": "buyer@example.com", "subject": "Fixture", "body": "Text"}
        with self.assertRaisesRegex(mail.MailError, "Use one of: contact@example.org, sales@example.org, "
                                    "tenders@example.com, contact@example.net"):
            self.run_tool("save_draft", **args, from_address="anbud@example.com")
        with self.assertRaisesRegex(mail.MailError, "reply alias"):
            self.run_tool("save_draft", **args, from_address="contact@example.net")
        self.connect.assert_not_called()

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
                    call("STORE", "42", f"{mode}FLAGS.SILENT", r"(\Seen)"),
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
            call("STORE", "42", "+FLAGS.SILENT", "($Junk)"),
            call("STORE", "42", "-FLAGS.SILENT", "($notjunk)"),
            call("FETCH", "42", "(UID FLAGS)"),
            call("FETCH", "42", "(UID FLAGS)"),
            call("STORE", "42", "-FLAGS.SILENT", "($Junk)"),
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


class ImaplibArgumentTests(unittest.TestCase):
    """STORE arguments pass the installed imaplib's own handling; 3.14 wraps flags with str methods."""

    class Recorder(mail.imaplib.IMAP4):
        def __init__(self):
            self.state, self.sent = "SELECTED", []

        def _simple_command(self, name, *args):
            self.sent.append((name, *args))
            return ("OK", [None])

        def _untagged_response(self, typ, dat, name):
            return typ, dat

    def test_store_flags_are_accepted_by_imaplib(self):
        imap = self.Recorder()
        mail.store_flag(imap, "42", rb"\Seen", True, {rb"\seen"})
        mail.store_flag(imap, "42", b"$Junk", False, {rb"\*"})
        state = (frozenset({rb"\draft"}), 10)
        with patch.object(mail, "draft_state", return_value=state):
            self.assertEqual(mail.remove_replaced_draft(imap, "42", state), "removed")
        mail.clear_deleted(imap, "42")
        self.assertEqual([tuple(map(str, args[2:])) for args in imap.sent if args[:2] == ("UID", "STORE")], [
            ("42", "+FLAGS.SILENT", r"(\Seen)"),
            ("42", "-FLAGS.SILENT", "($Junk)"),
            ("42", "+FLAGS.SILENT", r"(\Deleted)"),
            ("42", "-FLAGS.SILENT", r"(\Deleted)"),
        ])


class FakeDraftsImap:
    """A small stateful IMAP server for the fixed commands update_draft sends.

    UID commands sent while Trash is selected are recorded as "TRASH <command>".
    update_draft selects Trash only read-only, to search for and read an
    earlier backup and to check the backup again before removing the old
    draft; it writes there only with APPEND. The append options
    (fail_append, appenduid, after_append) apply to Drafts, and the trash_*
    options to the backup. drop_append and trash_drop_append answer OK without
    storing the message. after_trash_search runs after each SEARCH in Trash,
    after_select after each SELECT. unsolicited_fetch rows come before every
    FETCH reply, as a server may send FETCH responses for other messages
    (RFC 3501 7.4.2). trash_append_header is prepended to each message APPENDed
    to Trash, as by a server that adds a header on delivery.
    """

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
        self.appenduid = True
        self.fail_trash_append = False
        self.trash_appenduid = True
        self.drop_append = False
        self.trash_drop_append = False
        self.internaldate = b'28-Dec-2026 09:15:00 +0100'
        self.fail_expunge = False
        self.expunge_keeps = False
        self.after_append = None
        self.after_trash_search = None
        self.after_select = None
        self.unsolicited_fetch = []
        self.trash_append_header = b""

    @staticmethod
    def message(raw, *flags):
        return {"flags": set(flags), "raw": raw}

    def set_appenduid(self, value):
        """No APPENDUID in Drafts or Trash, as from a server without UIDPLUS responses."""
        self.appenduid = self.trash_appenduid = value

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
        if self.after_select:
            self.after_select(self, folder)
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
        trash = folder == '"Trash"'
        if self.fail_trash_append if trash else self.fail_append:
            return ("NO", [b"Quota exceeded"])
        if self.trash_drop_append if trash else self.drop_append:
            return ("OK", [b"APPEND completed"])
        if trash:
            payload = self.trash_append_header + payload
        uid = self.store_new(folder, self.message(payload, *mail.imaplib.ParseFlags(b"FLAGS " + flags.encode())))
        if self.trash_appenduid if trash else self.appenduid:
            self.codes.setdefault("APPENDUID", []).append(self.validity[folder] + b" %d" % uid)
        if self.after_append and not trash:
            self.after_append(self)
        return ("OK", [b"APPEND completed"])

    def expunge(self):
        raise AssertionError("A plain EXPUNGE would remove every deleted message in the folder.")

    def uid(self, command, *args):
        in_trash = self.selected == '"Trash"'
        self.calls.append(("TRASH " + command if in_trash else command, *args))
        box = self.folders[self.selected]
        if command == "FETCH":
            status, rows = self.fetch(box, int(args[0]), args[1])
            return (status, [*self.unsolicited_fetch, *rows])
        if command == "SEARCH":
            criteria = args[1:]
            if criteria[:1] == ("UID",):
                found = [uid for uid in box if uid == int(criteria[1])]
            elif in_trash:
                self.assertion(criteria[:2] == ("HEADER", "Message-ID") and criteria[3:] == ("UNDELETED",))
                wanted = criteria[2].strip('"')
                found = [
                    uid for uid, item in box.items()
                    if wanted in str(BytesParser(policy=policy.default).parsebytes(item["raw"])["Message-ID"])
                    and rb"\Deleted" not in item["flags"]
                ]
                if self.after_trash_search:
                    self.after_trash_search(self)
            else:
                self.assertion(criteria[:2] == ("HEADER", "Message-ID") and criteria[3:] == ("DRAFT", "UNDELETED"))
                wanted = criteria[2].strip('"')
                found = [
                    uid for uid, item in box.items()
                    if wanted in str(BytesParser(policy=policy.default).parsebytes(item["raw"])["Message-ID"])
                    and rb"\Draft" in item["flags"] and rb"\Deleted" not in item["flags"]
                ]
            return ("OK", [b" ".join(str(uid).encode("ascii") for uid in found)])
        if command == "STORE":
            if self.readonly:
                return ("NO", [b"Read-only"])
            uid, mode, flags = int(args[0]), args[1], args[2]
            changed = set(mail.imaplib.ParseFlags(b"FLAGS " + flags.encode("ascii")))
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

    def fetch(self, box, uid, items):
        if uid not in box:
            return ("OK", [None])
        item = box[uid]
        if items in ("(INTERNALDATE)", "(UID INTERNALDATE)"):
            return ("OK", [b'1 (UID %d INTERNALDATE "%s")' % (uid, self.internaldate)])
        if items == "(UID FLAGS RFC822.SIZE)":
            flags = b" ".join(sorted(item["flags"]))
            return ("OK", [b"1 (UID %d FLAGS (%s) RFC822.SIZE %d)" % (uid, flags, len(item["raw"]))])
        if "BODY.PEEK[]" in items:
            raw, size = item["raw"], len(item["raw"])
            if partial := re.search(r"BODY\.PEEK\[\]<0\.(\d+)>", items):
                raw = raw[:int(partial[1])]
            # A server may send the items in any order; FLAGS comes after the literal here.
            tail = b" FLAGS (%s))" % b" ".join(sorted(item["flags"])) if "FLAGS" in items else b")"
            return ("OK", [(b"1 (UID %d RFC822.SIZE %d BODY[]<0> {%d}" % (uid, size, len(raw)), raw), tail])
        header = item["raw"].split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"
        return ("OK", [(b"1 (UID %d BODY[HEADER] {%d}" % (uid, len(header)), header), b")"])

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


BACKUP_DATE = "Mon, 28 Dec 2026 09:15:00 +0100"  # FakeDraftsImap's INTERNALDATE.


def trash_backups(server):
    return list(server.folders['"Trash"'].values())


def assert_backup_of(case, server, *old):
    """Each Trash message is a read, non-draft backup of one old draft, outside its thread."""
    case.assertEqual(len(trash_backups(server)), len(old))
    for item, raw in zip(trash_backups(server), old):
        case.assertEqual(item["flags"], {rb"\Seen"})
        backup, previous = parse(item["raw"]), parse(raw)
        case.assertEqual(backup["Subject"], "Replaced draft: " + previous["Subject"])
        case.assertRegex(backup["Message-ID"], r"^<mcp-replaced-[0-9a-f]{64}@example\.org>$")
        case.assertEqual((backup["In-Reply-To"], backup["References"]), (None, None))
        added = [] if previous["Date"] else [("Date", BACKUP_DATE)]  # From the old draft's INTERNALDATE.
        case.assertEqual([(k, v) for k, v in backup.items() if k not in ("Subject", "Message-ID")],
                         added + [(k, v) for k, v in previous.items()
                                  if k not in ("Subject", "Message-ID", "In-Reply-To", "References")])
        case.assertEqual(item["raw"].split(b"\r\n\r\n", 1)[1], raw.split(b"\r\n\r\n", 1)[1])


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
        return [entry for entry in server.calls if entry[0] in ("APPEND", "STORE", "EXPUNGE")]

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
        assert_backup_of(self, server, draft_bytes())
        # The backup is saved first, in one APPEND. Trash is selected only read-only: to look for
        # an earlier call's backup, and to check that the backup is still there just before the
        # old draft is removed. Only SEARCH and FETCH are sent there.
        self.assertEqual([entry for entry in server.calls if entry[0] == "APPEND"], [
            ("APPEND", '"Trash"', r"(\Seen)"),
            ("APPEND", '"Drafts"', r"(\Draft)"),
        ])
        self.assertEqual({entry[0] for entry in server.calls if entry[0].startswith("TRASH ")},
                         {"TRASH SEARCH", "TRASH FETCH"})
        self.assertNotIn("COPY", [entry[0] for entry in server.calls])
        self.assertEqual([entry for entry in server.calls if entry[0] == "SELECT" and entry[1] == '"Trash"'],
                         [("SELECT", '"Trash"', True)] * 2)
        self.assertEqual([entry for entry in server.calls if entry[0] == "TRASH FETCH"],
                         [("TRASH FETCH", "100", "(UID FLAGS RFC822.SIZE)")])
        names = [entry[0] for entry in server.calls]
        self.assertLess(names.index("APPEND"), names.index("STORE"))
        self.assertEqual([entry for entry in server.calls if entry[0] in ("STORE", "EXPUNGE")], [
            ("STORE", "42", "+FLAGS.SILENT", r"(\Deleted)"),
            ("EXPUNGE", "42"),
        ])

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

    def test_revision_moves_between_address_and_from_aliases_only_when_asked(self):
        server = self.server()
        updated = self.update(from_address="tenders@example.com")
        self.assertEqual((updated["status"], updated["from"]), ("updated", "tenders@example.com"))
        message = BytesParser(policy=policy.default).parsebytes(self.drafts(server)[100]["raw"])
        self.assertEqual(message["From"], "tenders@example.com")

        # Omitting from_address never changes From: it would silently move the draft back.
        server = self.server(raw=draft_bytes(sender="tenders@example.com"))
        with self.assertRaisesRegex(mail.MailError, "From address"):
            self.update()
        self.assert_untouched(server)
        self.assertEqual(self.update(from_address="sales@example.org")["from"], "sales@example.org")
        server = self.server(raw=draft_bytes(sender="tenders@example.com"))
        self.assertEqual(self.update(from_address="contact@example.org")["from"], "contact@example.org")

    def test_reply_alias_draft_keeps_its_from(self):
        server = self.server(raw=draft_bytes(sender="contact@example.net"))
        for sender in ("contact@example.org", "sales@example.org"):
            with self.subTest(sender=sender), self.assertRaisesRegex(mail.MailError, "From address"):
                self.update(from_address=sender)
        self.assert_untouched(server)

        server = self.server(raw=draft_bytes(sender="someone@other.example"))
        with self.assertRaisesRegex(mail.MailError, "From address"):
            self.update(from_address="sales@example.org")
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
        self.assertEqual(len([entry for entry in server.calls if entry[0] == "APPEND" and entry[1] == '"Drafts"']), 1)
        # The retry found the first call's backup and did not save a second one.
        assert_backup_of(self, server, draft_bytes())
        self.assertEqual(len([entry for entry in server.calls if entry[0] == "APPEND" and entry[1] == '"Trash"']), 1)

    def test_old_uid_still_present_after_expunge_clears_deleted_so_retry_works(self):
        server = self.server()
        server.expunge_keeps = True
        with self.assertRaisesRegex(mail.MailError, "did not remove the previous version"):
            self.update()
        self.assertEqual(sorted(self.drafts(server)), [42, 100])
        self.assertEqual(self.drafts(server)[42]["flags"], {rb"\Draft"})
        self.assertEqual(server.calls[-1], ("STORE", "42", "-FLAGS.SILENT", r"(\Deleted)"))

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

    def test_trash_backup_is_a_read_non_draft_message_outside_the_reply_thread(self):
        # Mailspring threads by Message-ID and References. A byte-for-byte copy in Trash stayed
        # in the conversation: "One message in this thread is hidden", and the count went up.
        offer = (b"From: Buyer <buyer@example.com>\r\nTo: contact@example.org\r\n"
                 b"Subject: Offer\r\nMessage-ID: <offer@example.com>\r\n\r\n")
        old = draft_bytes(subject="Re: Offer", parent="<offer@example.com>")
        server = self.server(rb"\Draft", rb"$Custom", raw=old)
        server.folders["INBOX"][2] = FakeDraftsImap.message(offer)
        reply = {"reply_to": "example:10:2", "subject": "Re: Offer"}
        first = self.update(**reply)
        middle = self.drafts(server)[100]["raw"]
        second = self.update(draft=first["draft"], body="Third text", **reply)
        self.assertEqual(second["status"], "updated")
        self.assertNotIn("note", second)
        self.assertEqual(list(self.drafts(server)), [101])
        self.assertEqual(parse(self.drafts(server)[101]["raw"])["In-Reply-To"], "<offer@example.com>")
        assert_backup_of(self, server, old, middle)
        drafts = [uid for folder in server.folders.values() for uid, item in folder.items()
                  if rb"\Draft" in item["flags"]]
        self.assertEqual(drafts, [101])
        # No header of a backup names the conversation's messages.
        for item in trash_backups(server):
            head = item["raw"].split(b"\r\n\r\n", 1)[0]
            self.assertNotIn(b"offer@example.com", head)
            self.assertNotIn(parse(old)["Message-ID"].encode(), head)

    def test_trash_backup_rewrites_only_the_threading_headers(self):
        raw = (b"From: contact@example.org\r\nTo: buyer@example.com\r\n"
               b"subject: =?utf-8?q?R=C3=A4kning_f=C3=B6r_december?=\r\n"
               b"References: <a@example.com>\r\n <b@example.com>\r\nIn-Reply-To:\r\n\t<b@example.com>\r\n"
               b"message-id: <old@example.org>\r\nX-Kept: yes\r\nContent-Type: text/plain\r\n\r\n"
               b"Body\r\nReferences: <in-the-body@example.com>\r\n")
        backup = mail.trash_backup(raw)
        message = parse(backup)
        self.assertEqual(message["Subject"], "Replaced draft: Räkning för december")
        self.assertEqual((message["References"], message["In-Reply-To"], message["X-Kept"]), (None, None, "yes"))
        self.assertEqual(len(message.get_all("Message-ID")), 1)
        head, body = backup.split(b"\r\n\r\n", 1)
        self.assertNotIn(b"example.com>", head)
        self.assertTrue(head.isascii())
        self.assertEqual(body, b"Body\r\nReferences: <in-the-body@example.com>\r\n")
        self.assertEqual(mail.trash_backup(raw), backup)
        self.assertNotEqual(parse(mail.trash_backup(raw + b"x"))["Message-ID"], message["Message-ID"])
        # A draft without a subject or a blank line still gets a well-formed backup.
        bare = parse(mail.trash_backup(b"From: contact@example.org\r\nIn-Reply-To: <a@example.com>"))
        self.assertEqual((bare["Subject"], bare["From"], bare["In-Reply-To"]),
                         ("Replaced draft:", "contact@example.org", None))

    def test_backup_of_a_draft_without_date_gets_its_internaldate(self):
        # Mailspring's message id hashes the Date, so a dateless backup could differ between retries.
        server = self.server()
        self.update()
        backup = parse(trash_backups(server)[0]["raw"])
        self.assertEqual(backup.get_all("Date"), [BACKUP_DATE])
        self.assertEqual(mail.trash_backup(draft_bytes(), BACKUP_DATE), trash_backups(server)[0]["raw"])
        server.internaldate = b' 3-Jan-2027 23:59:01 -0530'
        self.assertEqual(mail.internal_date(server, "100"), "Sun, 03 Jan 2027 23:59:01 -0530")
        for broken in (b"30-Feb-2027 10:00:00 +0000", b"03-Foo-2027 10:00:00 +0000", b"garbage"):
            server.internaldate = broken
            self.assertIsNone(mail.internal_date(server, "100"))
        self.assertNotIn(b"\r\nDate:", mail.trash_backup(draft_bytes(), None))
        # A draft's own Date is kept, never doubled.
        dated = draft_bytes().replace(b"Subject:", b"Date: Tue, 1 Dec 2026 08:00:00 +0000\r\nSubject:")
        self.assertEqual(parse(mail.trash_backup(dated, BACKUP_DATE)).get_all("Date"),
                         ["Tue, 01 Dec 2026 08:00:00 +0000"])

    def test_backup_subject_reads_raw_8bit_bytes(self):
        for raw, expected in ((b"R\xc3\xa4kning", "Räkning"), (b"R\xe4kning", "Räkning"), (b"Plain", "Plain")):
            with self.subTest(raw=raw):
                backup = mail.trash_backup(b"From: contact@example.org\r\nSubject: " + raw + b"\r\n\r\nBody\r\n")
                self.assertTrue(backup.split(b"\r\n\r\n", 1)[0].isascii())
                self.assertEqual(parse(backup)["Subject"], "Replaced draft: " + expected)

    def test_size_limit_allows_exactly_30_mib(self):
        for size, kept in ((mail.DRAFT_BYTES_LIMIT, True), (mail.DRAFT_BYTES_LIMIT + 1, False)):
            with self.subTest(size=size):
                raw = draft_bytes()
                raw += b"x" * (size - len(raw))
                server = FakeDraftsImap({42: FakeDraftsImap.message(raw, rb"\Draft")})
                server.select('"Drafts"')
                self.assertEqual(mail.fetch_whole_draft(server, "42") is not None, kept)

    def test_missing_trash_or_failed_backup_refuses_before_any_change(self):
        for option in ("trash", "fail_trash_append", "trash_drop_append"):
            with self.subTest(option=option):
                server = self.server()
                server.trash_appenduid = False
                setattr(server, option, option != "trash")
                with self.assertRaises(mail.MailError):
                    self.update()
                self.assert_untouched(server)
                self.assertFalse([entry for entry in self.changes(server) if entry[:2] != ("APPEND", '"Trash"')])
                self.assertFalse(server.folders['"Trash"'])

    def test_backup_without_appenduid_is_confirmed_by_its_exact_bytes(self):
        server = self.server()
        server.trash_appenduid = False
        self.assertEqual(self.update()["status"], "updated")
        assert_backup_of(self, server, draft_bytes())
        self.assertEqual(list(self.drafts(server)), [100])

        # A message in Trash with the backup's Message-ID but other bytes is not the backup.
        server = self.server()
        server.trash_appenduid = False
        backup = mail.trash_backup(draft_bytes(), BACKUP_DATE)
        server.folders['"Trash"'][7] = FakeDraftsImap.message(backup.replace(b"First text", b"Other text"), rb"\Seen")
        server.trash_drop_append = True
        with self.assertRaisesRegex(mail.MailError, "Trash copy"):
            self.update()
        self.assert_untouched(server)

    def test_existing_backup_is_reused_only_when_identical_and_not_deleted(self):
        backup = mail.trash_backup(draft_bytes(), BACKUP_DATE)
        for name, raw, flags, appended in (("identical", backup, (rb"\Seen",), 0),
                                           ("deleted", backup, (rb"\Seen", rb"\Deleted"), 1),
                                           ("different", backup + b"x", (rb"\Seen",), 1)):
            with self.subTest(name=name):
                server = self.server()
                server.folders['"Trash"'][7] = FakeDraftsImap.message(raw, *flags)
                self.assertEqual(self.update()["status"], "updated")
                self.assertEqual(len([entry for entry in server.calls if entry[:2] == ("APPEND", '"Trash"')]), appended)
                self.assertEqual(server.folders['"Trash"'][7]["raw"], raw)

    def test_backup_deleted_after_the_trash_search_is_not_reused(self):
        # Another client marks the earlier backup \Deleted between the SEARCH and the FETCH.
        server = self.server()
        server.folders['"Trash"'][7] = FakeDraftsImap.message(mail.trash_backup(draft_bytes(), BACKUP_DATE), rb"\Seen")

        def delete(imap):
            imap.after_trash_search = None
            imap.folders['"Trash"'][7]["flags"].add(rb"\Deleted")
        server.after_trash_search = delete
        self.assertEqual(self.update()["status"], "updated")
        self.assertEqual(len([entry for entry in server.calls if entry[:2] == ("APPEND", '"Trash"')]), 1)
        self.assertEqual(server.folders['"Trash"'][100]["flags"], {rb"\Seen"})

    def test_backup_deleted_before_the_old_draft_is_removed_keeps_the_old_draft(self):
        server = self.server()
        server.after_append = lambda imap: imap.folders['"Trash"'][100]["flags"].add(rb"\Deleted")
        with self.assertRaisesRegex(mail.MailError, "Trash copy"):
            self.update()
        self.assertEqual(sorted(self.drafts(server)), [42, 100])
        self.assertEqual(self.drafts(server)[42]["flags"], {rb"\Draft"})
        self.assertFalse([entry for entry in server.calls if entry[0] in ("STORE", "EXPUNGE")])

        # The retry reuses the revision and saves a new backup in place of the deleted one.
        server.after_append = None
        updated = self.update()
        self.assertEqual((updated["status"], updated["draft"]), ("updated", "example:drafts:10:100"))
        self.assertEqual(list(self.drafts(server)), [100])
        self.assertEqual(server.folders['"Trash"'][101]["flags"], {rb"\Seen"})
        self.assertEqual(server.folders['"Trash"'][101]["raw"], mail.trash_backup(draft_bytes(), BACKUP_DATE))

        # Expunged from Trash (gone, not just \Deleted), or Trash renumbered: the old draft stays too.
        for name, change in (("expunged", lambda imap: imap.folders['"Trash"'].pop(100)),
                             ("renumbered", lambda imap: imap.validity.update({'"Trash"': b"21"}))):
            with self.subTest(name=name):
                server = self.server()
                server.after_append = change
                with self.assertRaisesRegex(mail.MailError, "Trash copy"):
                    self.update()
                self.assertEqual(sorted(self.drafts(server)), [42, 100])

    def test_revision_removed_during_the_trash_recheck_keeps_the_old_draft(self):
        # Another client removes, or marks \Deleted, the revision while Trash is selected for the
        # backup's recheck. The old draft must not be expunged: it would leave Drafts empty.
        for name, change in (("expunged", lambda imap: imap.folders['"Drafts"'].pop(100)),
                             ("deleted", lambda imap: imap.folders['"Drafts"'][100]["flags"].add(rb"\Deleted"))):
            with self.subTest(name=name):
                server = self.server()
                trash_selects = []

                def remove_revision(imap, folder, change=change):
                    if folder == '"Trash"':
                        trash_selects.append(folder)
                        if len(trash_selects) == 2:  # The first looks for an earlier backup.
                            change(imap)
                server.after_select = remove_revision
                with self.assertRaisesRegex(mail.MailError, "revised draft left Drafts"):
                    self.update()
                self.assertIn(42, self.drafts(server))
                self.assertEqual(self.drafts(server)[42]["flags"], {rb"\Draft"})
                self.assertFalse([entry for entry in server.calls if entry[0] in ("STORE", "EXPUNGE")])

                # The retry saves a new revision and reuses the backup.
                server.after_select = None
                updated = self.update()
                self.assertEqual(updated["status"], "updated")
                self.assertEqual([uid for uid, item in self.drafts(server).items()
                                  if rb"\Deleted" not in item["flags"]], [101])
                assert_backup_of(self, server, draft_bytes())

    def test_unsolicited_fetch_responses_for_other_messages_are_ignored(self):
        # RFC 3501 7.4.2: a server may send FETCH responses for other messages, for example the
        # \Deleted flag another client set. They must not count against the backup or the revision.
        for name, row in (("without UID", rb"7 (FLAGS (\Seen \Deleted))"),
                          ("with UID", rb"7 (UID 99 FLAGS (\Seen \Deleted) RFC822.SIZE 3)")):
            with self.subTest(name=name):
                server = self.server()
                server.set_appenduid(False)
                server.unsolicited_fetch = [row]
                updated = self.update()
                self.assertEqual((updated["status"], updated["draft"]), ("updated", "example:drafts:10:100"))
                self.assertEqual(list(self.drafts(server)), [100])
                assert_backup_of(self, server, draft_bytes())

                # An existing backup is reused too, not saved a second time.
                server = self.server()
                server.folders['"Trash"'][7] = FakeDraftsImap.message(
                    mail.trash_backup(draft_bytes(), BACKUP_DATE), rb"\Seen")
                server.unsolicited_fetch = [row]
                self.assertEqual(self.update()["status"], "updated")
                self.assertFalse([entry for entry in server.calls if entry[:2] == ("APPEND", '"Trash"')])

    def test_message_id_with_a_comment_is_recognised(self):
        # RFC 5322 allows CFWS around a msg-id. A client that saved the revision with a comment
        # after its Message-ID still holds the revision, so a retry must not append another.
        wire, message_id, _ = mail.compose_draft(None, **self.ARGS)
        for value in (f"{message_id} (saved by client)", f"(saved) {message_id}", f"\r\n {message_id} (a (nested) \\) one)"):
            with self.subTest(value=value):
                commented = wire.replace(f"Message-ID: {message_id}".encode(), f"Message-ID: {value}".encode())
                self.assertNotEqual(commented, wire)
                self.assertEqual(mail.header_message_id(commented), message_id)
                server = self.server()
                self.drafts(server)[43] = FakeDraftsImap.message(commented, rb"\Draft")
                updated = self.update()
                self.assertEqual((updated["status"], updated["draft"]), ("updated", "example:drafts:10:43"))
                self.assertEqual(list(self.drafts(server)), [43])
                self.assertFalse([entry for entry in server.calls if entry[:2] == ("APPEND", '"Drafts"')])
        for value in ("<other@example.org> (" + message_id + ")", message_id + " " + message_id,
                      message_id + " (unclosed", message_id[:-1], "x" + message_id):
            with self.subTest(value=value):
                self.assertNotEqual(mail.header_message_id(f"Message-ID: {value}\r\n\r\n".encode()), message_id)

    def test_server_that_changes_the_backup_on_append_still_confirms_it_by_appenduid(self):
        # Some servers add a header to an APPENDed message. APPENDUID names the stored backup, so its
        # size is not expected to equal the bytes sent.
        server = self.server()
        server.trash_append_header = b"X-Delivered: by the server\r\n"
        updated = self.update()
        self.assertEqual((updated["status"], updated["draft"]), ("updated", "example:drafts:10:100"))
        self.assertEqual(list(self.drafts(server)), [100])
        self.assertEqual(len(trash_backups(server)), 1)

        # A backup deleted before the old draft goes still keeps the old draft.
        server = self.server()
        server.trash_append_header = b"X-Delivered: by the server\r\n"
        server.after_append = lambda imap: imap.folders['"Trash"'][100]["flags"].add(rb"\Deleted")
        with self.assertRaisesRegex(mail.MailError, "Trash copy"):
            self.update()
        self.assertEqual(sorted(self.drafts(server)), [42, 100])

    def test_backup_of_an_exactly_30_mib_draft_is_confirmed_without_appenduid(self):
        # The backup's headers are longer than the draft's, so it is over 30 MiB.
        raw = draft_bytes()
        raw += b"x" * (mail.DRAFT_BYTES_LIMIT - len(raw))
        server = self.server(raw=raw)
        server.trash_appenduid = False
        self.assertGreater(len(mail.trash_backup(raw, BACKUP_DATE)), mail.DRAFT_BYTES_LIMIT)
        self.assertEqual(self.update()["status"], "updated")
        self.assertEqual(len(trash_backups(server)), 1)
        self.assertEqual(trash_backups(server)[0]["raw"], mail.trash_backup(raw, BACKUP_DATE))

    def test_message_id_must_match_exactly_not_as_a_substring(self):
        # IMAP SEARCH HEADER matches substrings: this draft has the revision's content, and its
        # Message-ID only mentions the revision's ID in a comment.
        wire, message_id, _ = mail.compose_draft(None, **self.ARGS)
        lookalike = wire.replace(f"Message-ID: {message_id}".encode(),
                                 f"Message-ID: <other@example.org> ({message_id})".encode())
        self.assertNotEqual(lookalike, wire)
        server = self.server()
        self.drafts(server)[43] = FakeDraftsImap.message(lookalike, rb"\Draft")
        updated = self.update()
        self.assertEqual((updated["status"], updated["draft"]), ("updated", "example:drafts:10:100"))
        self.assertEqual(sorted(self.drafts(server)), [43, 100])
        self.assertEqual(parse(self.drafts(server)[100]["raw"])["Message-ID"], message_id)

        # Without APPENDUID, an APPEND that stored nothing is not confirmed by the lookalike.
        server = self.server()
        server.set_appenduid(False)
        server.drop_append = True
        self.drafts(server)[43] = FakeDraftsImap.message(lookalike, rb"\Draft")
        with self.assertRaisesRegex(mail.MailError, "did not confirm"):
            self.update()
        self.assertEqual(sorted(self.drafts(server)), [42, 43])
        self.assertFalse([entry for entry in server.calls if entry[0] in ("STORE", "EXPUNGE")])

        # Nor is the target draft "unchanged" because of such a comment.
        server = self.server(raw=lookalike)
        self.assertEqual(self.update(draft="example:drafts:10:42")["status"], "updated")

    def test_interrupted_revision_retry_leaves_one_draft_and_one_backup(self):
        # The revision's APPEND is committed, but the connection drops before the old draft is removed.
        server = self.server()

        def drop(imap):
            imap.after_append = None
            raise ConnectionResetError
        server.after_append = drop
        with self.assertRaises(ConnectionResetError):
            self.update()
        self.assertEqual(sorted(self.drafts(server)), [42, 100])
        updated = self.update()
        self.assertEqual((updated["status"], updated["draft"]), ("updated", "example:drafts:10:100"))
        self.assertEqual(list(self.drafts(server)), [100])
        assert_backup_of(self, server, draft_bytes())

    def test_append_without_appenduid_is_found_by_message_id_and_content(self):
        # Without APPENDUID the revision is found by its Message-ID and checked by content, so the
        # call still removes the old draft instead of leaving both in Drafts.
        server = self.server()
        server.set_appenduid(False)
        updated = self.update()
        self.assertEqual((updated["status"], updated["draft"]), ("updated", "example:drafts:10:100"))
        self.assertEqual(list(self.drafts(server)), [100])
        assert_backup_of(self, server, draft_bytes())

        # An APPEND that answered OK but stored nothing is not trusted.
        server = self.server()
        server.set_appenduid(False)
        server.drop_append = True
        with self.assertRaisesRegex(mail.MailError, "did not confirm"):
            self.update()
        self.assert_untouched(server)
        self.assertFalse([entry for entry in server.calls if entry[0] in ("STORE", "EXPUNGE")])

        # Nor is an APPENDUID for another folder generation: the old draft stays.
        server = self.server()
        server.after_append = lambda imap: imap.codes.update(APPENDUID=[b"99 100"])
        with self.assertRaisesRegex(mail.MailError, "did not confirm"):
            self.update()
        self.assertEqual(self.drafts(server)[42]["flags"], {rb"\Draft"})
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
        assert_backup_of(self, server, old)
        self.assertEqual([entry for entry in server.calls if entry[0] in ("STORE", "EXPUNGE")], [
            ("STORE", "42", "+FLAGS.SILENT", r"(\Deleted)"), ("EXPUNGE", "42")])
        self.assertEqual(self.update(draft=updated["draft"])["status"], "unchanged")

    def test_keeps_the_files_a_mail_client_shows_on_its_own_drafts(self):
        server = self.server(raw=client_draft())
        # The client's draft has an HTML body, so a revision must name its format.
        with self.assertRaisesRegex(mail.MailError, "formatted"):
            self.update()
        self.assert_untouched(server)
        self.assertFalse(self.changes(server))
        updated = self.update(format="plain")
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

    def test_previous_draft_too_large_to_back_up_is_refused(self):
        # Its Trash backup needs the whole draft, so even replacing its files does not help.
        old = self.ours(("offer.pdf", b"%PDF one" * 100))
        server = self.server(raw=old)
        with patch.object(mail, "DRAFT_BYTES_LIMIT", len(old) - 1):
            for args in ({}, {"attachments": wire_items(("small.pdf", b"%PDF"))}, {"attachments": [], "format": "plain"}):
                with self.subTest(args=args), self.assertRaisesRegex(mail.MailError, "too large to keep a copy in Trash"):
                    self.update(**args)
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
        self.assertEqual(len([entry for entry in server.calls if entry[0] == "APPEND" and entry[1] == '"Drafts"']), 1)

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


LINKS_BODY = ("Hi Ann,\nThe plan is ready:\n[Offer & terms](https://example.com/offer?a=1&b=2)\n\n"
              "Thanks\nThe team")


def html_of(raw):
    return parse(raw).get_body(("html",)).get_content().replace("\r\n", "\n")


def plain_of(raw):
    return parse(raw).get_body(("plain",)).get_content().replace("\r\n", "\n")


class LinksDraftTests(unittest.TestCase):
    """format "links": a text/plain and text/html alternative built from the same body."""

    setUp = MailBoundaryTests.setUp
    run_tool = MailBoundaryTests.run_tool

    def save(self, body=LINKS_BODY, **args):
        self.imap.list.return_value = ("OK", [b'(\\HasNoChildren \\Drafts) "/" "Drafts"'])
        self.imap.uid.return_value = ("OK", [b""])
        self.imap.append.return_value = ("OK", [b"saved"])
        saved = self.run_tool("save_draft", to="buyer@example.com", subject="Offer", body=body, **args)
        return saved, self.imap.append.call_args.args[3]

    def test_links_draft_is_a_plain_and_html_alternative(self):
        saved, payload = self.save(format="links")
        message = parse(payload)
        self.assertEqual(message.get_content_type(), "multipart/alternative")
        self.assertEqual([part.get_content_type() for part in message.iter_parts()], ["text/plain", "text/html"])
        self.assertEqual(message["Message-ID"], saved["message_id"])
        self.assertEqual(message.get_boundary()[:8], "mcp-alt-")
        plain = plain_of(payload)
        self.assertEqual(plain.rstrip("\n"), "Hi Ann,\nThe plan is ready:\n"
                         "Offer & terms (https://example.com/offer?a=1&b=2)\n\nThanks\nThe team")
        # Each line is one <div>: a line break stays compact and an empty line stays empty.
        self.assertEqual(html_of(payload), (
            "<html><body>\n<div>Hi Ann,</div>\n<div>The plan is ready:</div>\n"
            '<div><a href="https://example.com/offer?a=1&amp;b=2">Offer &amp; terms</a></div>\n'
            "<div><br></div>\n<div>Thanks</div>\n<div>The team</div>\n</body></html>\n"))
        self.assertEqual(payload.count(b"MIME-Version"), 1)
        self.assertTrue(all(len(line) <= 998 for line in payload.split(b"\r\n")))
        self.assertNotIn(b"\n", payload.replace(b"\r\n", b""))
        # The default readback shows the plain version.
        self.imap.uid.side_effect = [("OK", [(b"1 (RFC822.SIZE 9 BODY[]<0> {9}", payload)]), ("OK", [b"42"])]
        entry = self.run_tool("read_message", message="example:drafts:10:42")
        self.assertEqual((entry["content_type"], entry["body"].replace("\r\n", "\n")), ("text/plain", plain))

    def test_text_is_escaped_and_never_raw_html(self):
        body = ('<b>Bold</b> & "quoted" <script>x()</script>\n'
                "  two  spaces [A <i>&</i> \"title\"](https://example.com/p?q='x'&r=%20#top) end\n"
                "[https://example.com](https://example.com)")
        _, payload = self.save(body, format="links")
        markup = html_of(payload)
        self.assertNotIn("<b>", markup)
        self.assertNotIn("<script", markup)
        self.assertNotIn("<i>", markup)
        self.assertIn("<div>&lt;b&gt;Bold&lt;/b&gt; &amp; &quot;quoted&quot; &lt;script&gt;x()&lt;/script&gt;</div>",
                      markup)
        self.assertIn('<div>&nbsp; two&nbsp; spaces <a href="https://example.com/p?q=&#x27;x&#x27;&amp;r=%20#top">'
                      "A &lt;i&gt;&amp;&lt;/i&gt; &quot;title&quot;</a> end</div>", markup)
        self.assertIn('<a href="https://example.com">https://example.com</a>', markup)
        self.assertEqual(markup.count("<a "), 2)
        plain = plain_of(payload)
        self.assertIn("A <i>&</i> \"title\" (https://example.com/p?q='x'&r=%20#top) end\nhttps://example.com\n",
                      plain)

    def test_unsafe_or_malformed_links_are_refused_before_login(self):
        bodies = [
            "[Click](javascript:alert(1))", "[Click](javascript:alert)", "[Img](data:text/html;base64,PHNjcmlwdD4=)",
            "[Mail](mailto:buyer@example.com)", "[Rel](/relative/path)", "[Proto](//example.com)",
            "[Ftp](ftp://example.com/file)", "[Upper](HTTPS://example.com)", "[Empty](https://)",
            "[Space](https://example.com/a b)", "[Paren](https://example.com/a_(b))",
            "[Quote](https://example.com/\"onmouseover=x)", "[Angle](https://example.com/<script>)",
            "[User](https://user:pass@example.com)", "[At](https://example.com@evil.example)",
            "[Host](https://exa_mple.com)", "[Dash](https://-example.com)", "[Dot](https://example..com)",
            "[Port](https://example.com:99999)", "[Pct](https://example.com/%zz)",
            "[Idn](https://exämple.com)", "[Bracket](https://[::1]/)", "[](https://example.com)",
            "[  ](https://example.com)", "[Two\nlines](https://example.com)", "[[Nested]](https://example.com)",
            "[Unclosed](https://example.com", "Text ](https://example.com)",
            "[Long](https://example.com/" + "a" * mail.URL_LIMIT + ")",
            "[" + "t" * (mail.LINK_TITLE_LIMIT + 1) + "](https://example.com)",
            "\n".join(f"[L{index}](https://example.com/{index})" for index in range(mail.LINK_LIMIT + 1)),
        ]
        for body in bodies:
            with self.subTest(body=body[:60]), self.assertRaises(mail.MailError):
                self.run_tool("save_draft", to="buyer@example.com", subject="Offer", body=body, format="links")
        for value in ("html", "markdown", "", "LINKS", True, None, ["links"]):
            with self.subTest(format=value), self.assertRaisesRegex(mail.MailError, "format"):
                self.run_tool("save_draft", to="buyer@example.com", subject="Offer", body="Text", format=value)
        with self.assertRaises(mail.MailError):
            self.run_tool("update_draft", draft="example:drafts:10:42", to="buyer@example.com", subject="Offer",
                          body="[Click](javascript:alert(1))", format="links")
        self.connect.assert_not_called()
        # The same text is literal in a plain draft, and the limit is exactly LINK_LIMIT.
        self.assertEqual(self.save("[Click](javascript:alert(1))")[0]["status"], "saved")
        body = "\n".join(f"[L{index}](https://example.com/{index})" for index in range(mail.LINK_LIMIT))
        self.assertEqual(html_of(self.save(body, format="links")[1]).count("<a "), mail.LINK_LIMIT)
        for url in ("http://example.com", "https://sub.example.co.uk:8443/a/b;c?d=e+f&g=%C3%A5#h~i",
                    "https://192.0.2.1/x", "https://localhost/"):
            with self.subTest(url=url):
                self.assertIn(f'href="{mail.html.escape(url)}"', html_of(self.save(f"[x]({url})", format="links")[1]))

    def test_links_drafts_deduplicate_and_plain_ids_stay_the_same(self):
        first, _ = self.save(format="links")
        self.imap.uid.return_value = ("OK", [b"42"])
        again = self.run_tool("save_draft", to="buyer@example.com", subject="Offer", body=LINKS_BODY, format="links")
        self.assertEqual((again["status"], again["message_id"]), ("already_saved", first["message_id"]))
        self.assertEqual(self.imap.append.call_count, 1)
        crlf = mail.compose_draft(None, "buyer@example.com", "Offer", LINKS_BODY.replace("\n", "\r\n"),
                                  body_format="links")
        self.assertEqual(crlf[1], first["message_id"])
        plain = mail.compose_draft(None, "buyer@example.com", "Offer", LINKS_BODY)
        self.assertEqual(mail.compose_draft(None, "buyer@example.com", "Offer", LINKS_BODY, body_format="plain")[:2],
                         plain[:2])
        self.assertNotEqual(plain[1], first["message_id"])
        self.assertEqual(parse(plain[0]).get_content_type(), "text/plain")
        # Pinned like plain drafts: the boundaries are derived from the content, never random.
        digest = "869d4e66da570c2a964913825de626b8ff4ba580c6ca6ba69b4ae490c0864be4"
        self.assertEqual(mail.compose_draft(None, "test@example.com", "Fixture", "Read [this](https://example.com/a)",
                                            body_format="links")[1], f"<mcp-draft-{digest}@example.org>")
        explicit, _ = self.save("Plain text", format="plain")
        self.assertEqual(explicit["message_id"], mail.compose_draft(None, "buyer@example.com", "Offer", "Plain text")[1])

    def test_links_with_attachments_alias_and_thread(self):
        raw = (b"To: Example Net <contact@example.net>\r\nFrom: Example Net <contact@example.net>\r\n"
               b"Reply-To: Buyer <buyer@example.com>\r\nMessage-ID: <form@example.net>\r\n\r\n")
        self.imap.list.return_value = ("OK", [b'(\\HasNoChildren \\Drafts) "/" "Drafts"'])
        self.imap.uid.side_effect = [("OK", [(b"1 (UID 2 BODY[HEADER] {106}", raw)]), ("OK", [b""])]
        self.imap.append.return_value = ("OK", [b"saved"])
        saved = self.run_tool("save_draft", to="buyer@example.com", subject="Re: Fixture", body=LINKS_BODY,
                              format="links", from_address="contact@example.net", reply_to="example:10:2",
                              attachments=wire_items(("quote.pdf", b"%PDF")))
        payload = self.imap.append.call_args.args[3]
        message = parse(payload)
        self.assertEqual((message["From"], message["In-Reply-To"], message.get_content_type()),
                         ("contact@example.net", "<form@example.net>", "multipart/mixed"))
        body, attachment = message.iter_parts()
        self.assertEqual(body.get_content_type(), "multipart/alternative")
        self.assertEqual([part.get_content_type() for part in body.iter_parts()], ["text/plain", "text/html"])
        self.assertEqual(files_of(payload), [("quote.pdf", "application/pdf", b"%PDF")])
        self.assertTrue(saved["message_id"].endswith("@example.net>"))
        content = mail.draft_content(payload)
        self.assertEqual((content[-3], len(content[-2]), len(content[-1])), ("multipart/mixed", 2, 1))
        with self.assertRaises(mail.MailError):
            self.run_tool("save_draft", to="buyer@example.com", subject="Re: Fixture", body=LINKS_BODY,
                          format="links", from_address="contact@example.net")

    def test_draft_content_survives_line_ending_changes_and_rejects_other_layouts(self):
        files = mail.decode_attachments(wire_items(("a.pdf", b"%PDF")))
        for attachments in ((), files):
            with self.subTest(attachments=bool(attachments)):
                wire = mail.compose_draft(None, "buyer@example.com", "Offer", LINKS_BODY, attachments=attachments,
                                          body_format="links")[0]
                expected = mail.draft_content(wire)
                self.assertIsNotNone(expected)
                self.assertEqual(mail.draft_content(wire.replace(b"\r\n", b"\n")), expected)
                self.assertEqual(mail.draft_content(wire.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")), expected)
                plain = mail.compose_draft(None, "buyer@example.com", "Offer", LINKS_BODY, attachments=attachments)[0]
                self.assertNotEqual(mail.draft_content(plain), expected)
                self.assertIsNone(mail.draft_content(wire.replace(b"text/html", b"text/enriched")))
                self.assertIsNone(mail.draft_content(wire.replace(b"text/plain", b"text/html")))
                self.assertNotEqual(mail.draft_content(wire.replace(b"offer?a=3D1", b"offer?a=3D2")), expected)

    def test_too_large_links_draft_is_refused_before_append(self):
        body = "😀" * (mail.TEXT_LIMIT - 40) + "[x](https://example.com)"
        with self.assertRaisesRegex(mail.MailError, "too large"):
            self.save(body, format="links")
        self.imap.append.assert_not_called()
        # The same text is accepted as a plain draft, and the largest ASCII links body fits.
        self.assertEqual(self.save(body)[0]["status"], "saved")
        body = ("&" * 100 + "\n") * (mail.TEXT_LIMIT // 101 - 1) + "[x](https://example.com)"
        _, payload = self.save(body, format="links")
        self.assertLess(len(payload), mail.MAIL_BYTES)
        self.assertIsNotNone(mail.draft_content(payload))

    def test_schema_offers_format_on_draft_writes_for_every_mailbox(self):
        for key in MAILBOXES:
            with self.subTest(key=key), patch.object(mail, "MAILBOX", MAILBOXES[key]):
                tools = {spec["name"]: spec for spec in mail.mcp_request({"method": "tools/list"})["tools"]}
                for name, spec in tools.items():
                    properties = spec["inputSchema"]["properties"]
                    self.assertEqual("format" in properties, name in mail.DRAFT_WRITES)
                    if name in mail.DRAFT_WRITES:
                        self.assertEqual(properties["format"]["enum"], ["plain", "links"])
                        self.assertNotIn("format", spec["inputSchema"]["required"])


class UpdateLinksDraftTests(unittest.TestCase):
    """update_draft writes and verifies links drafts and never drops formatting silently."""

    REF = UpdateDraftTests.REF
    ARGS = {"to": "buyer@example.com", "subject": "Fixture", "body": LINKS_BODY}
    server, drafts = UpdateDraftTests.server, UpdateDraftTests.drafts
    changes, assert_untouched = UpdateDraftTests.changes, UpdateDraftTests.assert_untouched
    revision = UpdateDraftAttachmentTests.revision

    def update(self, **args):
        return mail.dispatch({"name": "update_draft", "arguments": {"draft": self.REF, **self.ARGS, **args}},
                             self.connect)

    def links_draft(self, *files, body=LINKS_BODY):
        attachments = mail.decode_attachments(wire_items(*files))
        return mail.compose_draft(None, "buyer@example.com", "Fixture", body, attachments=attachments,
                                  body_format="links")[0]

    def test_plain_to_links_and_back(self):
        server = self.server()
        updated = self.update(format="links")
        self.assertEqual(updated["status"], "updated")
        raw = self.revision(server)
        self.assertEqual(parse(raw).get_content_type(), "multipart/alternative")
        self.assertIn('<a href="https://example.com/offer?a=1&amp;b=2">', html_of(raw))
        self.assertEqual(self.update(draft=updated["draft"], format="links")["status"], "unchanged")

        # Back to plain only on request: omitting format would drop the links silently.
        with self.assertRaisesRegex(mail.MailError, 'format "links"'):
            self.update(draft=updated["draft"])
        self.assertEqual(list(self.drafts(server)), [100])
        plain = self.update(draft=updated["draft"], format="plain")
        self.assertEqual(plain["status"], "updated")
        self.assertEqual(parse(self.revision(server)).get_content_type(), "text/plain")
        # A plain draft is still revised without a format, as before.
        self.assertEqual(self.update(draft=plain["draft"], body="Plain again")["status"], "updated")

    def test_formatted_drafts_are_not_revised_without_a_format(self):
        for name, raw in (("links", self.links_draft()), ("links with files", self.links_draft(("a.pdf", b"%PDF"))),
                          ("mail client", client_draft()),
                          ("html only", draft_bytes().replace(b"text/plain", b"text/html"))):
            for args in ({}, {"attachments": []}, {"keep_attachments": False}):
                with self.subTest(name=name, args=args):
                    server = self.server(raw=raw)
                    with self.assertRaisesRegex(mail.MailError, "formatted"):
                        self.update(**args)
                    self.assert_untouched(server)
                    self.assertFalse(self.changes(server))

    def test_links_revision_keeps_files_and_verifies_both_versions(self):
        server = self.server(raw=self.links_draft(("offer.pdf", b"%PDF one")))
        updated = self.update(format="links", body=LINKS_BODY + "\nP.S. [Terms](https://example.com/terms)")
        self.assertEqual(updated["status"], "updated")
        raw = self.revision(server)
        self.assertEqual(files_of(raw), [("offer.pdf", "application/pdf", b"%PDF one")])
        body, _ = parse(raw).iter_parts()
        self.assertEqual(body.get_content_type(), "multipart/alternative")
        self.assertIn('<div>P.S. <a href="https://example.com/terms">Terms</a></div>', html_of(raw))
        self.assertEqual(self.update(draft=updated["draft"], format="links",
                                     body=LINKS_BODY + "\nP.S. [Terms](https://example.com/terms)")["status"],
                         "unchanged")

        # A stored revision whose HTML differs is not trusted, so the old draft stays.
        for attachments in ((), (("offer.pdf", b"%PDF one"),)):
            with self.subTest(attachments=bool(attachments)):
                server = self.server(raw=self.links_draft(*attachments))
                server.after_append = lambda imap: imap.folders['"Drafts"'][100].update(
                    raw=imap.folders['"Drafts"'][100]["raw"].replace(b"/offer?", b"/other?", 1).replace(
                        b'href=3D"https://example.com/offer', b'href=3D"https://evil.example/offer'))
                with self.assertRaisesRegex(mail.MailError, "did not confirm"):
                    self.update(format="links", body="New [link](https://example.com/offer?x)")
                self.assertIn(42, self.drafts(server))
                self.assertNotIn(rb"\Deleted", self.drafts(server)[42]["flags"])

    def test_links_revision_keeps_alias_and_thread_rules(self):
        original = (b"To: Example Net <contact@example.net>\r\nFrom: Example Net <contact@example.net>\r\n"
                    b"Reply-To: Buyer <buyer@example.com>\r\nMessage-ID: <form@example.net>\r\n\r\n")
        server = self.server(raw=draft_bytes(sender="contact@example.net", parent="<form@example.net>"))
        server.folders["INBOX"][2] = FakeDraftsImap.message(original)
        with self.assertRaisesRegex(mail.MailError, "From address"):
            self.update(reply_to="example:10:2", format="links")
        with self.assertRaisesRegex(mail.MailError, "reply address"):
            self.update(reply_to="example:10:2", from_address="contact@example.net", to="other@example.com",
                        format="links")
        with self.assertRaisesRegex(mail.MailError, "reply alias"):
            self.update(from_address="contact@example.net", format="links")
        self.assert_untouched(server)
        updated = self.update(reply_to="example:10:2", from_address="contact@example.net", format="links")
        message = parse(self.revision(server))
        self.assertEqual((updated["status"], message["From"], message["In-Reply-To"], message.get_content_type()),
                         ("updated", "contact@example.net", "<form@example.net>", "multipart/alternative"))

        server = self.server(raw=draft_bytes(parent="<form@example.net>"))
        with self.assertRaisesRegex(mail.MailError, "same message"):
            self.update(format="links")
        self.assert_untouched(server)

    def test_too_large_previous_draft_is_refused_before_its_format_is_checked(self):
        old = self.links_draft(("offer.pdf", b"%PDF one" * 100))
        server = self.server(raw=old)
        with patch.object(mail, "DRAFT_BYTES_LIMIT", len(old) - 1):
            with self.assertRaisesRegex(mail.MailError, "too large to keep a copy in Trash"):
                self.update(attachments=[])
            self.assert_untouched(server)
        self.assertEqual(self.update(attachments=[], format="plain")["status"], "updated")
