"""Replay sendless-mcp's draft tools against the Mailspring sync engine's fake IMAP server.

Runs save_draft and update_draft from this checkout over IMAP inside a scenario of the
engine's test harness (github.com/Foundry376/Mailspring-Sync, test/), and prints what
the Mailspring client would show for the reply's conversation after each snapshot. It
rebuilds the client's view from the deltas the engine streams: the thread list counts
every message of the thread, and the open conversation hides a message whose copies are
all in Trash or Spam (app/src/flux/stores/message-store.ts) behind "N messages in this
thread are hidden". See README.md.

    cd <Mailspring-Sync>/test
    python3 <this dir>/replay.py <this dir>/revision.yaml <mailsync binary> [<sendless src>]
"""
import contextlib
import imaplib
import ssl
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, sys.argv[3] if len(sys.argv) > 3 else str(HERE.parent.parent / "src"))
sys.path.insert(0, str(Path.cwd()))  # The engine's test/ folder.
from harness.scenario import ScenarioRun, ServerSpec, load_scenario  # noqa: E402
from sendless_mcp import core  # noqa: E402
from sendless_mcp.config import Mailbox  # noqa: E402

scenario = load_scenario(Path(sys.argv[1]))
run = ScenarioRun(scenario, ServerSpec.parse(scenario["servers"][0]), binary=Path(sys.argv[2]))
state = {"ids": []}
out = []


def call(name, **arguments):
    server = run.server

    @contextlib.contextmanager
    def connect():
        try:
            context = ssl.create_default_context()
            context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
            imap = imaplib.IMAP4_SSL("127.0.0.1", server.port, ssl_context=context, timeout=8)
        except (ssl.SSLError, OSError):
            imap = imaplib.IMAP4("127.0.0.1", server.port, timeout=8)
        imap.login(server.username, server.password)
        try:
            yield imap
        finally:
            with contextlib.suppress(Exception):
                imap.logout()

    core.MAILBOX = Mailbox(key="t", address=server.email, imap_host="127.0.0.1", imap_port=server.port)
    return core.dispatch({"name": name, "arguments": arguments}, connect)


def sendless(arg):
    if "inbox" not in state:
        state["inbox"] = call("list_inbox")[0]["message"]
    fields = {"to": "buyer@buyer.test", "subject": "Re: Quote request", "body": arg["body"], "reply_to": state["inbox"]}
    if arg["op"] == "save":
        saved = call("save_draft", **fields)
        state["draft"] = call("search_drafts", field="message_id", query=saved["message_id"])[0]["message"]
    else:
        saved = call("update_draft", draft=state["draft"], **fields)
        state["draft"] = saved["draft"]
    out.append(f"sendless {arg['op']}: {saved['status']} {saved['message_id']}")


def client_view(tag):
    messages = {}
    for delta in run.ms.deltas("Message"):
        for model in delta.models:
            if delta.type == "persist":
                messages[model["id"]] = model
            else:
                messages.pop(model["id"], None)
    with run.ms.db() as db:
        roles = {row[0]: row[1] or row[2] for row in db.execute("SELECT id, json_extract(data, '$.role'), path FROM Folder")}
    thread = next(m["threadId"] for m in messages.values() if m.get("hMsgId") == "buyer@buyer.test")
    out.append(f"--- {tag}")
    shown = hidden = 0
    for m in sorted(messages.values(), key=lambda m: m.get("date", 0)):
        folders = [roles.get(f, f) for f in m.get("folders") or {}]
        trashed = bool(folders) and all(r in ("trash", "spam") for r in folders)
        if m.get("threadId") == thread:
            shown, hidden = shown + (not trashed), hidden + trashed
        where = "conversation" if m.get("threadId") == thread else "other thread"
        out.append(f"  {where:12} {m.get('subject', '')[:34]:34} draft={m.get('draft')!s:5} folders={folders}"
                   f"{' (hidden)' if trashed and m.get('threadId') == thread else ''}")
    out.append(f"  => thread list count {shown + hidden}, shown {shown}, hidden {hidden}")


original_op, original_step = run._server_op, run.run_step
run._server_op = lambda op, arg: sendless(arg) if op == "sendless" else original_op(op, arg)


def run_step(step, allow_client=True):
    result = original_step(step, allow_client)
    if isinstance(step, dict) and "snapshot" in step:
        client_view(step["snapshot"])
    return result


run.run_step = run_step
failures = run.run()
print(f"failures: {failures}")
print("\n".join(out))
sys.exit(1 if failures else 0)
