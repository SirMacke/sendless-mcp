# Mailspring replay of `update_draft`

`replay.py` runs this checkout's `save_draft` and `update_draft` over IMAP against the
fake server of the Mailspring sync engine's scenario harness
([Foundry376/Mailspring-Sync](https://github.com/Foundry376/Mailspring-Sync), `test/`),
and prints what the Mailspring client would show for the reply's conversation after each
snapshot. It is not part of the unit tests: it needs a built `mailsync` binary and the
engine's harness.

```sh
cd <Mailspring-Sync>/test
python3 <sendless-mcp>/tests/mailspring/replay.py <sendless-mcp>/tests/mailspring/revision.yaml \
  <path to mailsync> [<sendless-mcp src folder to test, default this checkout>]
```

## How Mailspring files a replaced draft

Read on engine `baf404e` and client `c1b76cb4f` (both `master`, 2026-12-28).

- **Threading** happens once, when the engine first stores a message
  (`MailSync/MailProcessor.cpp`, `insertMessage`, lines 194-225). It uses the Gmail
  thread id on Gmail, and otherwise any thread already holding the message's own
  Message-ID or one of its References. There is no subject fallback. A copy in another
  folder with the same headers is the same message, because its id is a hash of the
  Date, Subject, recipients and Message-ID (`MailUtils::idForMessage`, `MailUtils.cpp`),
  so it keeps its thread.
- **The client** hides a message in the open conversation when every copy is in Trash or
  Spam, and shows "One message in this thread is hidden" (`message-store.ts`, `items()`).
  The thread list counts every message of the thread (`thread-list-data-source.ts`).
- **A message with no copy left** keeps its row, with no folders, until the end of the
  first sync pass that starts after it lost its last copy (`MailStore.cpp`
  `refreshMessageFromPlacements`, `MailProcessor::sweepExpiredOrphans`,
  `SyncWorker::syncNow`). The background pass runs every 120 seconds (`main.cpp`).

A 1.8.0 backup (`UID COPY`) keeps the old draft's headers, so it is the old draft's row,
now in Trash: hidden in the conversation, but counted. A backup with a new Message-ID but
the reply's References still joins the conversation, and so does one without References
that keeps the old Message-ID. Since 1.8.1 the backup has neither, so it becomes a thread
of its own, and the old draft's row is removed one pass later.

## Result (2026-12-28)

`revision.yaml`: a reply saved with `save_draft`, then two `update_draft` calls, with
sync passes in between.

| After | 1.8.0 (`main`) | 1.8.1 |
|---|---|---|
| first revision, next pass | count 3, 1 hidden | count 3, 0 hidden: the old draft, with no folder, is still listed |
| first revision, one pass later | count 3, 1 hidden | count 2, 0 hidden |
| second revision, one pass later | count 4, 2 hidden | count 2, 0 hidden |

With 1.8.1 each backup is a separate "Replaced draft: Re: Quote request" thread in Trash.

## Live check in Mailspring

`live_check.py` runs the same flow on a real mailbox that Mailspring syncs, on one
disposable thread. It needs Python 3.11 or later and runs on Windows too.

- `run` APPENDs a self-addressed test message to the Inbox (nothing is sent), saves a
  reply draft and revises it twice. It first checks that the server has UIDPLUS and that
  the Inbox and the special-use Drafts and Trash exist and open read-write, as `cleanup`
  opens them (then leaves them with UNSELECT, or EXAMINE, never CLOSE or EXPUNGE), and
  stops before writing anything otherwise. Before each write it records, in the `--state` file,
  the Message-ID that write creates: the test message, every draft version and every
  "Replaced draft:" backup. The state file also records the IMAP account.
- `inspect` opens Mailspring's `edgehill.db` read-only (`mode=ro`) and passes only if the
  test conversation holds exactly two messages, the test message and the newest draft
  (marked as a draft, with the newest text), none of them hidden in Trash or Spam, and
  both backups are synced outside it. The first `inspect` that passes records the
  database path and the Mailspring account id in the state file; a failing one records
  nothing. Later runs of `inspect` must use the same `--db` and find the same account.
  `inspect --after-cleanup` needs that record (so an unrelated or empty database cannot
  pass, and it refuses if no `inspect` passed) and
  passes only when none of the recorded messages is left in that account. Both print NOT
  YET OR FAIL and exit 1 otherwise; Mailspring may need one or two sync passes (about 2
  minutes each).
- `cleanup` uses the account in the state file and deletes, by UID with `UID EXPUNGE`,
  only messages whose Message-ID is exactly one recorded there, in the Inbox and the
  server's special-use Drafts and Trash. It works after a failed `run`, and running it
  twice is harmless. Each folder is cleaned on its own: one it cannot find or open is
  reported, the others are still cleaned, and it exits 1.

The IMAP password is read only from `SENDLESS_CHECK_PASSWORD` and never printed.

All four steps were run on 2026-12-28 against the engine harness's fake Dovecot server
with Python 3.14 (`inspect` passed after one sync pass, `inspect --after-cleanup` after
two), and `inspect` was checked against hand-built databases that must fail: a backup in
the conversation, the old draft still listed, an old body, a missing backup. The later
changes (the preflight in `run`, per-folder `cleanup`, and the recorded database and
account) were checked only against a scripted fake IMAP connection and hand-built
databases: `run` without Trash stops before writing, `cleanup` without Trash still
cleans the Inbox and Drafts and exits 1, and `--after-cleanup` fails without a first
`inspect`, on another database, and on a database without the recorded account.
