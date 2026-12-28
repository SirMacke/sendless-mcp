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
disposable thread: `run` APPENDs a self-addressed test message to the Inbox (nothing is
sent), saves a reply draft and revises it twice; `inspect` reads Mailspring's
`edgehill.db` read-only and reports what shares the conversation; `cleanup` deletes, by
UID, only the test message, the draft and its "Replaced draft:" backups, after checking
each one's subject and Message-ID. The IMAP password is read from
`SENDLESS_CHECK_PASSWORD`. It runs on Windows (Python 3.11 or later) as well. All three
steps were run against the engine harness's fake server on 2026-12-28.
