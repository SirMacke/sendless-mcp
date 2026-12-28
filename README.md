# sendless-mcp

An IMAP [MCP](https://modelcontextprotocol.io) server where agents read mail
and write drafts but can never send. You review each draft in your own mail
client and send it yourself.

Linux with systemd only. Python 3.11+, standard library only.

## Why

- **It can't send, by design.** There is no SMTP code and no send tool. The
  broker runs only a fixed list of operations: no move, no raw IMAP, no
  general delete.
- **The password stays in a separate broker** that runs under its own systemd
  user. The agent's process never holds it.
- **Draft revisions are safe.** The old version is saved to Trash, and the
  copy confirmed; the copy and the revision are checked again just before the
  old version is removed. If
  a call is interrupted after the revision is saved but before the old version
  is removed, both stay in Drafts until the same update is retried; the retry
  reuses the saved revision and backup. IMAP has no transaction across
  folders, so another mail client that deletes the backup from Trash, or the
  revision from Drafts, in the last few commands of a call can still leave
  the old version in neither folder.
- **Attachments come only from a locked outbox**: a private 0700 folder that
  refuses symlinks, hard links and hidden files.

## How it works

```
agent ── stdio ──> MCP client ── Unix socket ──> broker ── TLS ──> IMAP server
                   agent's user,                 own uid,
                   no password                   holds the password
```

The client relays calls and reads attachments from the outbox. The broker
checks every request against its allowlist before it logs in.

## Quick start

You need root on the Linux machine where the agent runs, and an IMAP server
with `UIDPLUS` and `SPECIAL-USE` folders (most hosted providers have both).
Prefer an app password that can use IMAP but not SMTP. Replace `work` with
your mailbox key and `agent` with the agent's user.

```sh
# 1. Install root-owned, so the agent can't change the code that holds the password.
git clone --branch v1.6.0 https://github.com/SirMacke/sendless-mcp.git
cd sendless-mcp
sudo python3 -m venv /opt/sendless-mcp
sudo /opt/sendless-mcp/bin/pip install .

# 2. Write the config (no secrets): set address and imap_host (username is
#    optional); delete the example alias lines and [mailboxes.personal] table.
sudo install -d -m 0755 /etc/sendless-mcp
sudo install -m 0644 examples/config.toml /etc/sendless-mcp/config.toml
sudoedit /etc/sendless-mcp/config.toml

# 3. Store the password, alone on one line, in a root-only file.
sudo install -d -m 0700 /etc/sendless-mcp/work
sudo sh -c 'umask 077; cat > /etc/sendless-mcp/work/imap-password'   # paste, Enter, Ctrl-D

# 4. Install the systemd units and let the agent's user connect.
sudo install -m 0644 examples/systemd/sendless-mcp@.socket examples/systemd/sendless-mcp@.service /etc/systemd/system/
sudo groupadd --system sendless-mcp
sudo usermod -aG sendless-mcp agent        # takes effect at the agent's next login
sudo systemctl daemon-reload
sudo systemctl enable --now sendless-mcp@work.socket

# 5. As the agent's user: create the outbox and check the config.
install -d -m 0700 ~/mail-outbox
/opt/sendless-mcp/bin/sendless-mcp work --check

# 6. Register it with Claude Code, then ask a new session to list the inbox.
claude mcp add --scope user work-mail -- /opt/sendless-mcp/bin/sendless-mcp work
```

Before you trust it with real mail, save and revise one test draft. Check in
your mail client that it has the right From address and that the old version
is in Trash. For Codex, `.mcp.json` and more mailboxes, see
[Configuration](docs/configuration.md).

## Tools

| Tool | What it does |
|---|---|
| `list_inbox` | Lists recent Inbox headers without marking them read. |
| `read_message` | Reads one Inbox, Sent or Drafts message (text body only). |
| `search_sent` | Searches Sent by recipient, text, Message-ID or thread. |
| `search_drafts` | Searches Drafts by recipient, Message-ID or thread. |
| `save_draft` | Saves a new plain-text draft, optionally with clickable links, a reply thread or attachments. |
| `update_draft` | Replaces a draft; the old version goes to Trash as "Replaced draft: ...". |
| `set_read` | Sets or clears `\Seen`. |
| `set_junk` | Sets or clears `$Junk` without moving the message. |

Arguments, message references and result codes are in
[docs/tools.md](docs/tools.md).

## Learn more

<a id="threat-model"></a>

- [Threat model](docs/threat-model.md): what sendless-mcp stops, and what it
  doesn't.
- [Comparison](docs/comparison.md) with other IMAP MCP servers, including
  where this one is weaker.
- [Configuration](docs/configuration.md): config reference, MCP client setup
  and the systemd units.
- [Limits and security notes](docs/security.md): sizes, timeouts and draft
  editing caveats.
- [Tools](docs/tools.md) and [Development](docs/development.md).
- [SECURITY.md](SECURITY.md) to report a vulnerability, and the
  [CHANGELOG](CHANGELOG.md).

## License

[MIT](LICENSE)
