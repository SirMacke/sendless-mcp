# Development

```sh
python3 -m venv .venv && .venv/bin/pip install -e .
.venv/bin/python -m unittest discover -s tests -v
```

The tests run offline against a fake IMAP server and need Linux, because the
outbox checks use `/proc/self/fd`. CI runs them on Python 3.11 to 3.14.

CI also runs [tests/systemd/check.sh](../tests/systemd/check.sh). It installs
the example units unchanged and calls `list_inbox` through the client and the
sandboxed broker, over TLS to a local fake IMAP server. The script changes
system state, so run it only on a disposable machine.

[tests/mailspring](../tests/mailspring/README.md) replays `save_draft` and
`update_draft` against the Mailspring sync engine's fake IMAP server and shows
what Mailspring would list in the conversation. It needs a built engine, so
CI does not run it.

## Architecture

```
agent (MCP host) ── stdio ──> sendless-mcp work          runs as the agent's user, no password
                                   │  one JSON line per call, attachments as bytes
                                   ▼
                     /run/sendless-mcp-work.sock         root:sendless-mcp 0660
                                   │  systemd socket activation
                                   ▼
                      sendless-mcp work broker           DynamicUser, LoadCredential=imap-password
                                   │  fixed IMAP commands over TLS
                                   ▼
                              IMAP server
```

Both roles are the same Python module. The client only relays calls and reads
attachment files from the outbox. The broker checks every request against the
allowlist before it logs in, and it never receives or opens a file path.
