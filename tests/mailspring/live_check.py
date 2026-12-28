"""Live check of update_draft in Mailspring, on one disposable self-addressed thread.

    run      APPENDs a test message to the Inbox (nothing is sent), saves a reply draft to it
             with save_draft and revises it twice with update_draft, from this checkout.
    inspect  reads Mailspring's local database read-only and reports which messages share
             the test conversation, as Mailspring will show and count them.
    cleanup  deletes, by UID, only the messages `run` created: the test message, the draft
             and the "Replaced draft:" backups in Trash. It checks each one's subject and
             Message-ID first.

The IMAP password comes from the SENDLESS_CHECK_PASSWORD environment variable and is never
printed. Everything else needed later is written to the --state file (no secrets).

    python live_check.py run --user LOGIN --address MAILBOX --state state.json
    python live_check.py inspect --state state.json --db PATH\\TO\\edgehill.db
    python live_check.py cleanup --user LOGIN --state state.json

Runs on Windows too: the broker's Linux-only file checks are never called here.
"""
import argparse
import contextlib
import imaplib
import json
import os
import re
import secrets
import sqlite3
import ssl
import sys
import time
from email.utils import formatdate
from pathlib import Path

for name in ("O_DIRECTORY", "O_NOFOLLOW", "O_CLOEXEC", "O_NONBLOCK"):
    if not hasattr(os, name):  # Windows; only the broker's config loader uses them.
        setattr(os, name, 0)
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from sendless_mcp import core  # noqa: E402
from sendless_mcp.config import Mailbox  # noqa: E402

FOLDERS = ("INBOX", "Drafts", "Trash")


def connect(args):
    @contextlib.contextmanager
    def session():
        if args.insecure_plain:  # Only for the local fake server in the engine's test harness.
            imap = imaplib.IMAP4(args.host, args.port, timeout=20)
        else:
            imap = imaplib.IMAP4_SSL(args.host, args.port, ssl_context=ssl.create_default_context(), timeout=20)
        imap.login(args.user, os.environ["SENDLESS_CHECK_PASSWORD"])
        try:
            yield imap
        finally:
            with contextlib.suppress(Exception):
                imap.logout()
    return session


def ok(response):
    status, values = response
    if status != "OK":
        raise SystemExit(f"IMAP command failed: {values!r}")
    return values


def run(args):
    if Path(args.state).exists():
        raise SystemExit(f"{args.state} exists: run cleanup for it first, or pick another --state.")
    domain = args.address.rsplit("@", 1)[1]
    marker = f"sendless-check-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
    root_id = f"<{marker}@{domain}>"
    root = (f"From: {args.address}\r\nTo: {args.address}\r\nSubject: {marker}\r\nMessage-ID: {root_id}\r\n"
            f"Date: {formatdate(usegmt=True)}\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
            "Disposable message for a sendless-mcp update_draft check. Nothing was sent.\r\n").encode()
    state = {"marker": marker, "address": args.address, "host": args.host, "root": root_id, "drafts": []}
    Path(args.state).write_text(json.dumps(state, indent=2))
    session = connect(args)
    with session() as imap:
        ok(imap.append("INBOX", r"(\Seen)", None, root))
        code = imap.response("APPENDUID")[1][-1].split()
        validity, uid = code[0].decode(), code[1].decode()
    core.MAILBOX = Mailbox(key="check", address=args.address, imap_host=args.host, imap_port=args.port)
    core.ID_PREFIX = "mcp"

    def call(name, **arguments):
        return core.dispatch({"name": name, "arguments": arguments}, session)

    fields = {"to": args.address, "subject": f"Re: {marker}", "reply_to": f"check:{validity}:{uid}"}
    saved = call("save_draft", body="Version 1 of the test reply.", **fields)
    state["drafts"].append(saved["message_id"])
    draft = call("search_drafts", field="message_id", query=saved["message_id"])[0]["message"]
    for version in (2, 3):
        updated = call("update_draft", draft=draft, body=f"Version {version} of the test reply.", **fields)
        print(f"update_draft: {updated['status']}")
        if updated["status"] != "updated":
            raise SystemExit("Unexpected update_draft result; run cleanup.")
        draft = updated["draft"]
        state["drafts"].append(updated["message_id"])
        Path(args.state).write_text(json.dumps(state, indent=2))
    print(f"Done. In Mailspring, look for the Inbox conversation {marker!r}.")


def inspect(args):
    state = json.loads(Path(args.state).read_text())
    db = sqlite3.connect(f"file:{Path(args.db).as_posix()}?mode=ro", uri=True, timeout=30)
    folders = {}
    for folder_id, data in db.execute("SELECT id, data FROM Folder"):
        data = json.loads(data)
        folders[folder_id] = data.get("role") or data.get("path")

    def where(data):
        if isinstance(data.get("folders"), dict):  # Newer engines: every copy.
            return sorted(folders.get(f, "?") for f in data["folders"])
        folder = data.get("folder") or {}
        return [folder.get("role") or folder.get("path") or "?"]

    root = db.execute("SELECT threadId FROM Message WHERE headerMessageId = ?", (state["root"].strip("<>"),)).fetchone()
    if not root:
        raise SystemExit("Mailspring has not synced the test message yet. Wait for a sync pass and retry.")
    rows = db.execute("SELECT headerMessageId, draft, subject, threadId, data FROM Message WHERE subject LIKE ?",
                      (f"%{state['marker']}%",)).fetchall()
    in_thread = [r for r in rows if r[3] == root[0]]
    for header_id, draft, subject, thread_id, data in rows:
        print(f"{'conversation' if thread_id == root[0] else 'other thread':12}  draft={draft}  "
              f"folders={where(json.loads(data))}  {subject}")
    hidden = [r for r in in_thread
              if (places := where(json.loads(r[4]))) and all(f in ("trash", "spam") for f in places)]
    expected = {state["root"].strip("<>"), state["drafts"][-1].strip("<>")}
    print(f"Conversation: {len(in_thread)} messages (thread list count), {len(hidden)} hidden in Trash or Spam.")
    if {r[0] for r in in_thread} == expected and not hidden:
        print("PASS: only the test message and the newest draft are in the conversation.")
    else:
        print("NOT YET OR FAIL: expected only the test message and the newest draft. "
              "Wait another sync pass (about 2 minutes) and inspect again.")


def cleanup(args):
    state = json.loads(Path(args.state).read_text())
    marker = state["marker"]
    known = {state["root"], *state["drafts"]}
    with connect(args)() as imap:
        for folder in FOLDERS:
            ok(imap.select(folder))
            found = ok(imap.uid("SEARCH", None, "SUBJECT", f'"{marker}"'))
            uids = found[0].split() if found and found[0] else []
            ours = []
            for uid in uids:
                rows = ok(imap.uid("FETCH", uid, "(BODY.PEEK[HEADER.FIELDS (SUBJECT MESSAGE-ID)])"))
                header = b"".join(part[1] for part in rows if isinstance(part, tuple)).decode("utf-8", "replace")
                message_id = (re.search(r"(?im)^message-id:\s*(<[^>]+>)", header) or [None, ""])[1]
                subject = (re.search(r"(?im)^subject:\s*(.+)$", header) or [None, ""])[1]
                replaced = folder == "Trash" and message_id.startswith("<mcp-replaced-") and subject.startswith("Replaced draft:")
                if marker in subject and (message_id in known or replaced):
                    ours.append(uid)
                else:
                    print(f"{folder}: left UID {uid.decode()} alone ({subject.strip()!r}, {message_id}).")
            for uid in ours:
                ok(imap.uid("STORE", uid, "+FLAGS.SILENT", r"(\Deleted)"))
                ok(imap.uid("EXPUNGE", uid))  # UID EXPUNGE (RFC 4315): only this message.
            print(f"{folder}: deleted {len(ours)} test message(s).")
    print("Cleanup done. Mailspring drops them on its next sync pass.")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=("run", "inspect", "cleanup"))
    parser.add_argument("--state", required=True)
    parser.add_argument("--host", default="imap.migadu.com")
    parser.add_argument("--port", type=int, default=993)
    parser.add_argument("--user", help="IMAP login (run, cleanup)")
    parser.add_argument("--address", help="Mailbox address, used as From and To (run)")
    parser.add_argument("--db", help="Mailspring's edgehill.db (inspect)")
    parser.add_argument("--insecure-plain", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    {"run": run, "inspect": inspect, "cleanup": cleanup}[args.command](args)


if __name__ == "__main__":
    main()
