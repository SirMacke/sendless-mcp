"""Live check of update_draft in Mailspring, on one disposable self-addressed thread.

    run      checks that the server has UIDPLUS and that the Inbox, Drafts and Trash open
             read-write, as cleanup opens them (without expunging). It then APPENDs a test
             message to the Inbox (nothing is sent), saves a reply draft to it with
             save_draft and revises it twice with update_draft, from this checkout.
             Before each write it records the Message-ID that write will create (the test
             message, each draft version and each "Replaced draft:" backup) in the --state
             file, so cleanup finds everything even if run stops partway.
    inspect  reads Mailspring's local database read-only and checks the test conversation:
             exactly the test message and the newest draft, with both backups outside it.
             The first inspect that passes records the database path and the Mailspring
             account in the --state file; later inspects must use the same. With
             --after-cleanup it checks instead that none of the recorded messages is left
             in that account of that database, and refuses if no inspect has passed.
    cleanup  deletes, by UID, only messages whose Message-ID is exactly one recorded in the
             state file, in the Inbox and the server's special-use Drafts and Trash, on the
             account recorded there. It works after a failed run too, and a folder it
             cannot open does not stop it from cleaning the others.

The IMAP password comes only from the SENDLESS_CHECK_PASSWORD environment variable and is
never printed. The state file holds no secrets.

    python live_check.py run --user LOGIN --address MAILBOX --state state.json
    python live_check.py inspect --state state.json --db PATH\\TO\\edgehill.db
    python live_check.py cleanup --state state.json
    python live_check.py inspect --state state.json --db PATH\\TO\\edgehill.db --after-cleanup

Exit status: 0 for a pass, 1 for "not yet or fail", 2 for a usage or setup error.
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
from email.parser import BytesParser
from email import policy
from email.utils import formatdate
from pathlib import Path

for name in ("O_DIRECTORY", "O_NOFOLLOW", "O_CLOEXEC", "O_NONBLOCK"):
    if not hasattr(os, name):  # Windows; only the broker's config loader uses them.
        setattr(os, name, 0)
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from sendless_mcp import core  # noqa: E402
from sendless_mcp.config import Mailbox  # noqa: E402

PASSWORD = "SENDLESS_CHECK_PASSWORD"
KEY = "check"
BODIES = [f"Version {n} of the test reply." for n in (1, 2, 3)]


def fail(message, status=2):
    print(message, file=sys.stderr)
    raise SystemExit(status)


def password():
    value = os.environ.get(PASSWORD)
    if not value:
        fail(f"{PASSWORD} is not set. Put the IMAP app password in it (it is never printed).")
    return value


def connect(account, insecure_plain=False):
    secret = password()

    @contextlib.contextmanager
    def session():
        if insecure_plain:  # Only for the local fake server in the engine's test harness.
            imap = imaplib.IMAP4(account["host"], account["port"], timeout=20)
        else:
            imap = imaplib.IMAP4_SSL(account["host"], account["port"],
                                     ssl_context=ssl.create_default_context(), timeout=20)
        try:
            imap.login(account["user"], secret)
        except imaplib.IMAP4.error:
            fail("IMAP login failed. Check the login and the app password.")
        try:
            yield imap
        finally:
            with contextlib.suppress(Exception):
                imap.logout()
    return session


def ok(response):
    status, values = response
    if status != "OK":
        raise core.MailError(f"IMAP command failed: {values!r}")
    return values


def load(path):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        fail(f"{path} does not exist.")


def save(path, state):
    Path(path).write_text(json.dumps(state, indent=2))


def recorded(state):
    """Every Message-ID run may have created, in the order it planned them."""
    return [state["root"], *state["drafts"], *state["backups"]]


def record(path, state, kind, message_id):
    if message_id not in state[kind]:
        state[kind].append(message_id)
        save(path, state)


def preflight(imap):
    """Fail before anything is written if cleanup could not reach every folder run writes to."""
    capabilities = b" ".join(v for v in ok(imap.capability()) if isinstance(v, bytes)).upper().split()
    if b"UIDPLUS" not in capabilities:
        fail("The server has no UIDPLUS, so update_draft cannot run and cleanup cannot remove single messages.")
    try:
        names = ["INBOX", core.special_folder(imap, "drafts"), core.special_folder(imap, "trash")]
        if len(set(names)) != 3:
            fail("The Inbox, Drafts and Trash are not three different folders.")
        # Read-write, as cleanup opens them: a folder that is only readable fails here, not in cleanup.
        for name in names:
            core.select_folder(imap, name, readonly=False)
        # Leave the last one without CLOSE, which would expunge every \Deleted message in it.
        if b"UNSELECT" in capabilities:
            ok(imap.unselect())
        else:
            core.select_folder(imap, "INBOX")  # EXAMINE also leaves it without expunging.
    except (core.MailError, imaplib.IMAP4.error) as error:
        fail(f"Preflight failed, nothing was written: {error}")


def use_mailbox(account):
    core.MAILBOX = Mailbox(key=KEY, address=account["address"], imap_host=account["host"],
                           imap_port=account["port"])
    core.ID_PREFIX = "mcp"


def run(args):
    if not (args.user and args.address):
        fail("run needs --user and --address.")
    if Path(args.state).exists():
        fail(f"{args.state} exists: run cleanup for it first, or pick another --state.")
    account = {"user": args.user, "address": args.address, "host": args.host, "port": args.port}
    session = connect(account, args.insecure_plain)
    domain = args.address.rsplit("@", 1)[1]
    marker = f"sendless-check-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
    root_id = f"<{marker}@{domain}>"
    root = (f"From: {args.address}\r\nTo: {args.address}\r\nSubject: {marker}\r\nMessage-ID: {root_id}\r\n"
            f"Date: {formatdate(usegmt=True)}\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
            "Disposable message for a sendless-mcp update_draft check. Nothing was sent.\r\n").encode()
    state = {"account": account, "marker": marker, "root": root_id, "drafts": [], "backups": [],
             "newest_body": BODIES[-1], "complete": False}
    use_mailbox(account)
    with session() as imap:
        preflight(imap)
        save(args.state, state)  # Before the first write.
        ok(imap.append("INBOX", r"(\Seen)", None, root))
        validity = core.select_folder(imap, "INBOX")
        found = ok(imap.uid("SEARCH", None, "HEADER", "Message-ID", f'"{root_id}"'))
        uids = found[0].split() if found and found[0] else []
        if len(uids) != 1:
            fail("The test message was not found in the Inbox after APPEND. Run cleanup.", 1)
        reply_to = f"{KEY}:{validity}:{uids[0].decode()}"
    fields = {"to": args.address, "subject": f"Re: {marker}", "reply_to": reply_to}

    def call(name, **arguments):
        return core.dispatch({"name": name, "arguments": arguments}, session)

    def planned_draft(body):
        with session() as imap:
            return core.compose_draft(imap, body=body, **fields)[1]

    record(args.state, state, "drafts", planned_draft(BODIES[0]))
    saved = call("save_draft", body=BODIES[0], **fields)
    record(args.state, state, "drafts", saved["message_id"])
    print(f"save_draft: {saved['status']}")
    if saved["status"] != "saved":
        fail("Unexpected save_draft result. Run cleanup.", 1)
    draft = call("search_drafts", field="message_id", query=saved["message_id"])[0]["message"]
    for body in BODIES[1:]:
        record(args.state, state, "drafts", planned_draft(body))
        with session() as imap:  # The backup's Message-ID is derived from the stored draft.
            validity, uid = core.valid_ref(draft, "drafts")
            if core.select_folder(imap, core.special_folder(imap, "drafts")) != validity:
                fail("Drafts changed. Run cleanup.", 1)
            raw = core.fetch_whole_draft(imap, uid)
            if raw is None:
                fail("The draft could not be read back. Run cleanup.", 1)
            record(args.state, state, "backups", core.backup_message_id(raw))
        updated = call("update_draft", draft=draft, body=body, **fields)
        record(args.state, state, "drafts", updated["message_id"])
        print(f"update_draft: {updated['status']}")
        if updated["status"] != "updated":
            fail("Unexpected update_draft result. Run cleanup.", 1)
        draft = updated["draft"]
    state["complete"] = True
    save(args.state, state)
    print(f"Done. In Mailspring, look for the Inbox conversation {marker!r}.")


def unbracket(message_id):
    return message_id.strip().strip("<>")


def inspect(args):
    if not args.db:
        fail("inspect needs --db.")
    state = load(args.state)
    db_path = Path(args.db).resolve()
    if not db_path.is_file():
        fail(f"{db_path} does not exist.")
    db = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=30)
    bound = state.get("passed_inspect")
    if bound and os.path.normcase(bound["db"]) != os.path.normcase(str(db_path)):
        fail(f"The state file was first inspected with {bound['db']}, not {db_path}. Pass that --db.")
    if args.after_cleanup:
        # Without this, an unrelated or empty database would pass: nothing recorded is in it.
        if not bound:
            fail("No inspect has passed for this state file. Run inspect without --after-cleanup first, "
                 "before cleanup, until it passes, so the database and account are recorded.")
        if not db.execute("SELECT COUNT(*) FROM Folder WHERE accountId = ?", (bound["account"],)).fetchone()[0]:
            fail(f"Mailspring account {bound['account']} recorded by the first inspect is not in {db_path}.")
        accounts = {bound["account"]}
    else:
        # The engine does not fill its Account table, so the account is the one that holds the test
        # message, whose Message-ID is random and whose To is the recorded address.
        address = state["account"]["address"].lower()
        root_ids = (unbracket(state["root"]), f"<{unbracket(state['root'])}>")
        accounts = {account for account, data in db.execute(
            "SELECT accountId, data FROM Message WHERE headerMessageId IN (?, ?)", root_ids)
            if address in {str(c.get("email", "")).lower() for c in json.loads(data).get("to") or []}}
        if not accounts:
            fail("Mailspring has not synced the test message yet. Wait for a sync pass and retry.", 1)
        if len(accounts) > 1:
            fail("The test message is in more than one Mailspring account; inspect cannot tell them apart.")
        account = next(iter(accounts))
        if bound and bound["account"] != account:
            fail(f"The test message is in Mailspring account {account}, but the passing inspect found "
                 f"{bound['account']}.")
    marks = ",".join("?" * len(accounts))
    folders = {}
    for folder_id, data in db.execute("SELECT id, data FROM Folder"):
        data = json.loads(data)
        folders[folder_id] = data.get("role") or data.get("path")

    def where(data):
        if isinstance(data.get("folders"), dict):  # Newer engines: every copy.
            return sorted(folders.get(f, "?") for f in data["folders"])
        folder = data.get("folder") or {}
        return [folder.get("role") or folder.get("path") or "?"] if folder else []

    def rows(sql, params=()):
        return db.execute(
            f"SELECT id, headerMessageId, draft, subject, threadId, data FROM Message "
            f"WHERE accountId IN ({marks}) AND {sql}", (*accounts, *params)).fetchall()

    def show(label, row):
        print(f"{label:13} draft={row[2]}  folders={where(json.loads(row[5]))}  <{unbracket(row[1])}>  {row[3]}")

    def by_id(message_id):
        return rows("headerMessageId IN (?, ?)", (unbracket(message_id), f"<{unbracket(message_id)}>"))

    if args.after_cleanup:
        left = [row for message_id in recorded(state) for row in by_id(message_id)]
        for row in left:
            show("still listed", row)
        if left:
            print(f"NOT YET: {len(left)} recorded message(s) still in Mailspring. "
                  "Wait a sync pass (about 2 minutes) and inspect again.")
            raise SystemExit(1)
        print("PASS: none of the recorded messages is left in Mailspring.")
        return

    problems = []
    root = by_id(state["root"])
    if len(root) != 1:
        fail("Mailspring has not synced the test message yet. Wait for a sync pass and retry.", 1)
    thread = root[0][4]
    in_thread = rows("threadId = ?", (thread,))
    for row in in_thread:
        show("conversation", row)
    newest = unbracket(state["drafts"][-1])
    expected = {unbracket(state["root"]), newest}
    actual = [unbracket(row[1]) for row in in_thread]
    if len(in_thread) != 2 or set(actual) != expected:
        problems.append(f"the conversation holds {len(in_thread)} messages, expected only the test message "
                        "and the newest draft")
    for row in in_thread:
        if (places := where(json.loads(row[5]))) and all(place in ("trash", "spam") for place in places):
            problems.append(f"<{unbracket(row[1])}> is hidden in Trash or Spam")
    draft_rows = [row for row in in_thread if unbracket(row[1]) == newest]
    if draft_rows:
        row = draft_rows[0]
        if row[2] != 1:
            problems.append("the newest draft is not marked as a draft")
        body = db.execute("SELECT value FROM MessageBody WHERE id = ?", (row[0],)).fetchone()
        text = (body[0] if body and body[0] else "") + " " + (json.loads(row[5]).get("snippet") or "")
        if state["newest_body"] not in text:
            problems.append("the newest draft's body is not the newest version (or not synced yet)")
    if not state.get("complete"):
        problems.append("run did not finish; inspect only after a complete run")
    for message_id in state["backups"]:
        found = by_id(message_id)
        for row in found:
            show("backup", row)
        if not found:
            problems.append(f"backup <{unbracket(message_id)}> is not in Mailspring yet")
        elif any(row[4] == thread for row in found):
            problems.append(f"backup <{unbracket(message_id)}> is in the conversation")
    print(f"Conversation: {len(in_thread)} messages (thread list count).")
    if problems:
        print("NOT YET OR FAIL: " + "; ".join(problems) + ". Wait another sync pass (about 2 minutes) "
              "and inspect again.")
        raise SystemExit(1)
    if not bound:  # Only a passing inspect binds the state file to this database and account.
        state["passed_inspect"] = {"db": str(db_path), "account": account}
        save(args.state, state)
    print("PASS: the conversation holds exactly the test message and the newest draft, "
          "and both backups are outside it.")


def header_message_id(imap, uid):
    rows = ok(imap.uid("FETCH", uid, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])"))
    header = b"".join(part[1] for part in rows if isinstance(part, tuple))
    values = BytesParser(policy=policy.compat32).parsebytes(header, headersonly=True).get_all("Message-ID", [])
    return [re.sub(r"\s+", "", str(value)) for value in values]


def cleanup(args):
    state = load(args.state)
    account = state["account"]
    if args.user and args.user != account["user"]:
        fail(f"The state file belongs to the login {account['user']!r}, not {args.user!r}.")
    known = recorded(state)
    use_mailbox(account)
    failed = []
    with connect(account, args.insecure_plain)() as imap:
        capabilities = b" ".join(v for v in ok(imap.capability()) if isinstance(v, bytes)).upper().split()
        if b"UIDPLUS" not in capabilities:
            fail("The server has no UIDPLUS, so single messages cannot be removed safely.")
        # Each folder on its own: a missing special-use folder must not strand the others' messages.
        for scope in ("inbox", "drafts", "trash"):
            folder = scope
            try:
                folder = "INBOX" if scope == "inbox" else core.special_folder(imap, scope)
                ok(imap.select(folder))
                ours = []
                for message_id in known:
                    found = ok(imap.uid("SEARCH", None, "HEADER", "Message-ID", f'"{message_id}"'))
                    for uid in (found[0].split() if found and found[0] else []):
                        if header_message_id(imap, uid) == [message_id]:
                            ours.append(uid)
                        else:
                            print(f"{folder}: left UID {uid.decode()} alone "
                                  "(its Message-ID is not exactly a recorded one).")
                for uid in dict.fromkeys(ours):
                    ok(imap.uid("STORE", uid, "+FLAGS.SILENT", r"(\Deleted)"))
                    ok(imap.uid("EXPUNGE", uid))  # UID EXPUNGE (RFC 4315): only this message.
                print(f"{folder}: deleted {len(set(ours))} test message(s).")
            except (core.MailError, imaplib.IMAP4.error) as error:
                failed.append(folder)
                print(f"{folder}: not cleaned: {error}", file=sys.stderr)
    if failed:
        fail(f"Cleanup incomplete: {', '.join(failed)} could not be cleaned. Fix that and run cleanup again.", 1)
    print("Cleanup done. Mailspring drops them on its next sync pass.")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=("run", "inspect", "cleanup"))
    parser.add_argument("--state", required=True)
    parser.add_argument("--host", default="imap.migadu.com", help="IMAP host (run)")
    parser.add_argument("--port", type=int, default=993, help="IMAP port (run)")
    parser.add_argument("--user", help="IMAP login (run; cleanup checks it against the state file)")
    parser.add_argument("--address", help="Mailbox address, used as From and To (run)")
    parser.add_argument("--db", help="Mailspring's edgehill.db (inspect)")
    parser.add_argument("--after-cleanup", action="store_true", help="inspect: check that cleanup is done")
    parser.add_argument("--insecure-plain", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        {"run": run, "inspect": inspect, "cleanup": cleanup}[args.command](args)
    except (core.MailError, imaplib.IMAP4.error) as error:
        fail(f"{error} Run cleanup for this --state." if args.command == "run" else str(error), 1)


if __name__ == "__main__":
    main()
