"""The Mailspring live check's own safety steps, against a scripted IMAP connection and hand-built databases."""
import contextlib
import importlib.util
import io
import json
import sqlite3
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import Mock

SPEC = importlib.util.spec_from_file_location(
    "live_check", Path(__file__).resolve().parent / "mailspring" / "live_check.py")
live_check = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(live_check)


class ScriptedImap:
    """Accepts read-only SELECTs everywhere, and read-write ones except in the folders listed."""

    def __init__(self, readonly_folders=(), capabilities=b"IMAP4rev1 UIDPLUS UNSELECT"):
        self.readonly_folders = set(readonly_folders)
        self.capabilities = capabilities
        self.calls = []

    def capability(self):
        return ("OK", [self.capabilities])

    def list(self, *args):
        return ("OK", [b'(\\HasNoChildren \\Drafts) "/" "Drafts"', b'(\\HasNoChildren \\Trash) "/" "Trash"'])

    def select(self, folder, readonly=False):
        self.calls.append(("SELECT", folder, readonly))
        if not readonly and folder in self.readonly_folders:
            # imaplib raises this when a read-write SELECT is answered [READ-ONLY].
            raise live_check.imaplib.IMAP4.readonly(f"{folder} is not writable")
        return ("OK", [b"1"])

    def response(self, name):
        return (name, [b"10"])

    def unselect(self):
        self.calls.append(("UNSELECT",))
        return ("OK", [b"done"])

    def __getattr__(self, name):  # close, expunge, store, append, uid: never in a preflight.
        def refuse(*args):
            raise AssertionError(f"preflight sent {name}")
        return refuse


class PreflightTests(unittest.TestCase):
    def test_opens_each_folder_read_write_like_cleanup_and_never_expunges(self):
        for capabilities, last in ((b"IMAP4rev1 UIDPLUS UNSELECT", ("UNSELECT",)),
                                   (b"IMAP4rev1 UIDPLUS", ("SELECT", "INBOX", True))):
            with self.subTest(capabilities=capabilities):
                imap = ScriptedImap(capabilities=capabilities)
                live_check.preflight(imap)
                self.assertEqual(imap.calls, [("SELECT", "INBOX", False), ("SELECT", '"Drafts"', False),
                                              ("SELECT", '"Trash"', False), last])

    def test_folder_that_refuses_a_read_write_select_fails_before_any_write(self):
        imap = ScriptedImap(readonly_folders={'"Drafts"'})
        with contextlib.redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit) as stopped:
            live_check.preflight(imap)
        self.assertEqual(stopped.exception.code, 2)
        self.assertIn("nothing was written", error.getvalue())


ROOT_ID = "<sendless-check-1@example.org>"
DRAFTS = ["<mcp-draft-1@example.org>", "<mcp-draft-2@example.org>", "<mcp-draft-3@example.org>"]
BACKUPS = ["<mcp-replaced-1@example.org>", "<mcp-replaced-2@example.org>"]


class InspectBindingTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.state = self.folder / "state.json"
        self.state.write_text(json.dumps({
            "account": {"user": "me", "address": "me@example.org", "host": "imap.example.org", "port": 993},
            "marker": "sendless-check-1", "root": ROOT_ID, "drafts": DRAFTS, "backups": BACKUPS,
            "newest_body": "Version 3 of the test reply.", "complete": True,
        }))

    def database(self, name, *, extra_in_thread=False):
        path = self.folder / name
        db = sqlite3.connect(path)
        db.executescript("CREATE TABLE Folder (id TEXT, accountId TEXT, data TEXT);"
                         "CREATE TABLE Message (id TEXT, accountId TEXT, headerMessageId TEXT, draft INTEGER,"
                         " subject TEXT, threadId TEXT, data TEXT);"
                         "CREATE TABLE MessageBody (id TEXT, value TEXT);")
        db.executemany("INSERT INTO Folder VALUES (?, 'acc', ?)", [
            ("f-inbox", json.dumps({"role": "inbox"})), ("f-drafts", json.dumps({"role": "drafts"})),
            ("f-trash", json.dumps({"role": "trash"}))])

        def message(row_id, message_id, draft, thread, folder):
            data = {"to": [{"email": "me@example.org"}], "folders": {folder: True}}
            db.execute("INSERT INTO Message VALUES (?, 'acc', ?, ?, 'subject', ?, ?)",
                       (row_id, message_id.strip("<>"), draft, thread, json.dumps(data)))
        message("m-root", ROOT_ID, 0, "t-1", "f-inbox")
        message("m-draft", DRAFTS[-1], 1, "t-1", "f-drafts")
        db.execute("INSERT INTO MessageBody VALUES ('m-draft', 'Version 3 of the test reply.')")
        if extra_in_thread:
            message("m-old", DRAFTS[1], 1, "t-1", "f-drafts")
        for index, backup in enumerate(BACKUPS):
            message(f"m-backup-{index}", backup, 0, f"t-backup-{index}", "f-trash")
        db.commit()
        db.close()
        return path

    def inspect(self, db, after_cleanup=False):
        args = Namespace(state=str(self.state), db=str(db), after_cleanup=after_cleanup)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                live_check.inspect(args)
            except SystemExit as stopped:
                return stopped.code
        return 0

    def test_failed_inspect_records_nothing_and_after_cleanup_refuses(self):
        failing = self.database("failing.db", extra_in_thread=True)
        self.assertEqual(self.inspect(failing), 1)
        self.assertNotIn("passed_inspect", json.loads(self.state.read_text()))
        # Cleanup has not run, but a database without the recorded messages must not pass either.
        empty = self.database("empty.db")
        with sqlite3.connect(empty) as db:
            db.execute("DELETE FROM Message")
        self.assertEqual(self.inspect(empty, after_cleanup=True), 2)
        self.assertEqual(self.inspect(failing, after_cleanup=True), 2)

    def test_passing_inspect_binds_the_database_and_account(self):
        passing = self.database("passing.db")
        self.assertEqual(self.inspect(passing), 0)
        bound = json.loads(self.state.read_text())["passed_inspect"]
        self.assertEqual((bound["db"], bound["account"]), (str(passing.resolve()), "acc"))
        # Another database is refused, also after cleanup.
        other = self.database("other.db")
        self.assertEqual(self.inspect(other), 2)
        self.assertEqual(self.inspect(other, after_cleanup=True), 2)
        # The bound one passes after cleanup once the recorded messages are gone.
        self.assertEqual(self.inspect(passing, after_cleanup=True), 1)
        with sqlite3.connect(passing) as db:
            db.execute("DELETE FROM Message")
        self.assertEqual(self.inspect(passing, after_cleanup=True), 0)


if __name__ == "__main__":
    unittest.main()
