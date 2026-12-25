"""The tools through the real imaplib, against a small IMAP server on a local socket.

The other tests replace the connection, so they cannot notice when a Python
release changes which arguments imaplib accepts or how it writes them.
"""

import imaplib
import re
import socketserver
import threading
import unittest
from unittest.mock import patch

from sendless_mcp import config
from sendless_mcp import core as mail

MAILBOX = config.parse({"mailboxes": {
    "example": {"address": "contact@example.org", "imap_host": "imap.example.org"},
}}).mailboxes["example"]
MESSAGE = (b"From: Buyer <buyer@example.com>\r\nTo: contact@example.org\r\nSubject: Question\r\n"
           b"Message-ID: <question@example.com>\r\n\r\nHello\r\n")


class Session(socketserver.StreamRequestHandler):
    """Answers the commands the broker sends and refuses anything not written exactly as IMAP requires."""

    def send(self, *lines):
        self.wfile.write(b"".join(line + b"\r\n" for line in lines))

    def handle(self):
        self.box, self.validity = None, b"0"
        self.send(b"* OK ready")
        while line := self.rfile.readline():
            tag, command = line.rstrip(b"\r\n").split(b" ", 1)
            self.server.commands.append(command.decode("ascii"))
            for pattern, answer in self.COMMANDS:
                if match := re.fullmatch(pattern, command):
                    self.send(tag + b" " + answer(self, *match.groups()))
                    break
            else:
                self.send(tag + b" BAD syntax error")
            if command == b"LOGOUT":
                return

    def capability(self):
        self.send(b"* CAPABILITY IMAP4rev1 UIDPLUS")
        return b"OK done"

    def list_folders(self):
        for name in (b"Drafts", b"Sent", b"Trash"):
            self.send(b'* LIST (\\HasNoChildren \\' + name + b') "/" "' + name + b'"')
        return b"OK done"

    def select(self, mode, name):
        self.box, self.writable = self.server.folders[name.strip(b'"').decode("ascii")], mode == b"SELECT"
        self.send(b"* %d EXISTS" % len(self.box), rb"* OK [PERMANENTFLAGS (\Seen \Draft \Deleted \*)] ok",
                  b"* OK [UIDVALIDITY 10] ok")
        return b"OK [READ-WRITE] done" if self.writable else b"OK [READ-ONLY] done"

    def search(self, criteria):
        found = dict(self.box)
        if match := re.match(rb"UID (\d+)", criteria):
            found = {uid: found[uid] for uid in found if uid == int(match[1])}
        if match := re.search(rb'HEADER Message-ID "([^"]+)"', criteria):
            found = {uid: item for uid, item in found.items() if match[1] in item["raw"]}
        self.send(b" ".join([b"* SEARCH", *(b"%d" % uid for uid in found)]))
        return b"OK done"

    def fetch(self, uids, items):
        for uid in map(int, uids.split(b",")):
            item = self.box[uid]
            row = b"* 1 FETCH (UID %d FLAGS (%s) RFC822.SIZE %d" % (
                uid, b" ".join(sorted(item["flags"])), len(item["raw"]))
            if b"BODY.PEEK" in items:
                whole = b"BODY.PEEK[]" in items
                data = item["raw"] if whole else item["raw"].split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"
                row += b" BODY[] {%d}\r\n" % len(data) + data
            self.send(row + b")")
        return b"OK done"

    def store(self, uid, sign, flags):
        if not self.writable:
            return b"NO read-only"
        current, changed = self.box[int(uid)]["flags"], set(flags.split())
        self.box[int(uid)]["flags"] = current | changed if sign == b"+" else current - changed
        return b"OK done"

    def add(self, name, flags, raw):
        folder = self.server.folders[name.decode("ascii")]
        uid = max(folder, default=99) + 1
        folder[uid] = {"flags": set(flags), "raw": raw}
        return uid

    def copy(self, uid, name):
        item = self.box[int(uid)]
        return b"OK [COPYUID 10 %s %d] done" % (uid, self.add(name, item["flags"], item["raw"]))

    def append(self, name, flags, size):
        self.send(b"+ go ahead")
        raw = self.rfile.read(int(size))
        self.rfile.readline()
        return b"OK [APPENDUID 10 %d] done" % self.add(name, flags.split(), raw)

    def expunge(self, uid):
        if rb"\Deleted" in self.box[int(uid)]["flags"]:
            del self.box[int(uid)]
        return b"OK done"

    COMMANDS = [
        (rb"CAPABILITY", capability),
        (rb'LOGIN "?user"? "secret"', lambda self: b"OK done"),
        (rb'LIST "" "\*"', list_folders),
        (rb'(SELECT|EXAMINE) (INBOX|"\w+")', select),
        (rb"UID SEARCH (.+)", search),
        (rb"UID FETCH ([\d,]+) \(([^()]+(?:\([^()]*\)[^()]*)?)\)", fetch),
        (rb"UID STORE (\d+) ([+-])FLAGS\.SILENT \(([\\$\w]+)\)", store),
        (rb'UID COPY (\d+) "(\w+)"', copy),
        (rb'APPEND "(\w+)" \(([\\\w]+)\) \{(\d+)\}', append),
        (rb"UID EXPUNGE (\d+)", expunge),
        (rb"LOGOUT", lambda self: b"OK done"),
    ]


class RealImaplibTests(unittest.TestCase):
    def setUp(self):
        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Session)
        self.server.daemon_threads = True
        self.addCleanup(self.server.server_close)
        self.server.folders = {"INBOX": {42: {"flags": set(), "raw": MESSAGE}}, "Drafts": {}, "Sent": {}, "Trash": {}}
        self.server.commands = []
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        for name, value in (("MAILBOX", MAILBOX), ("ID_PREFIX", "mcp")):
            patcher = patch.object(mail, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def connect(self):
        imap = imaplib.IMAP4(*self.server.server_address, timeout=5)
        imap.login("user", "secret")
        return imap

    def call(self, name, **args):
        return mail.dispatch({"name": name, "arguments": args}, self.connect)

    def flags(self, folder, uid):
        return self.server.folders[folder][uid]["flags"]

    def test_reading(self):
        [entry] = self.call("list_inbox")
        self.assertEqual((entry["message"], entry["subject"]), ("example:10:42", "Question"))
        self.assertEqual(self.call("read_message", message="example:10:42")["body"].strip(), "Hello")
        self.assertEqual(self.flags("INBOX", 42), set())

    def test_set_read_and_set_junk(self):
        ref = "example:10:42"
        self.call("set_read", message=ref, read=True)
        self.assertEqual(self.flags("INBOX", 42), {rb"\Seen"})
        self.call("set_read", message=ref, read=False)
        self.assertEqual(self.flags("INBOX", 42), set())
        self.server.folders["INBOX"][42]["flags"] = {b"$notjunk"}
        self.call("set_junk", message=ref, junk=True)
        self.assertEqual(self.flags("INBOX", 42), {b"$Junk"})
        self.call("set_junk", message=ref, junk=False)
        self.assertEqual(self.flags("INBOX", 42), set())

    def test_save_draft_then_update_draft_leaves_one_draft_and_a_backup(self):
        fields = {"to": "buyer@example.com", "subject": "Answer"}
        first = self.call("save_draft", body="First text", **fields)
        self.assertEqual(first["status"], "saved")
        [entry] = self.call("search_drafts", field="message_id", query=first["message_id"])
        updated = self.call("update_draft", draft=entry["message"], body="Revised text", **fields)
        self.assertEqual((updated["status"], updated.get("note")), ("updated", None))
        [draft] = self.server.folders["Drafts"].values()
        self.assertIn(b"Revised text", draft["raw"])
        self.assertEqual(draft["flags"], {rb"\Draft"})
        [backup] = self.server.folders["Trash"].values()
        self.assertIn(b"First text", backup["raw"])
        self.assertEqual(backup["flags"], {rb"\Seen"})

    def test_a_failed_removal_takes_the_deleted_flag_back(self):
        first = self.call("save_draft", to="buyer@example.com", subject="Answer", body="First text")
        [entry] = self.call("search_drafts", field="message_id", query=first["message_id"])
        with patch.object(Session, "COMMANDS", [row for row in Session.COMMANDS if b"EXPUNGE" not in row[0]]):
            with self.assertRaisesRegex(mail.MailError, "did not remove the previous version"):
                self.call("update_draft", draft=entry["message"], to="buyer@example.com", subject="Answer",
                          body="Revised text")
        self.assertEqual([item["flags"] for item in self.server.folders["Drafts"].values()], [{rb"\Draft"}] * 2)


if __name__ == "__main__":
    unittest.main()
