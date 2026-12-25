# Configuration

The [Quick start](../README.md#quick-start) installs one mailbox. This page
covers the requirements, the config file, MCP client setup and the systemd
units.

## Requirements

- Linux with systemd, Python 3.11+ (standard library only), and root on the
  machine where the agent runs.
- **A dedicated login, if your provider allows it.** Many providers let you
  create an app password or a second identity for the same mailbox. Prefer one
  that can use IMAP but not SMTP.
- The IMAP server needs `UIDPLUS` and `SPECIAL-USE` folders (`\Drafts`,
  `\Sent`, `\Trash`) for every tool. Most hosted providers have both.
- Install the package **root-owned**, as in the Quick start, so the agent
  cannot change the code that holds the password. The package is not on PyPI
  yet; install from a checkout, which also holds the example files.

## Config file

One TOML file, `/etc/sendless-mcp/config.toml`, owned by root with mode 0644.
Start from [examples/config.toml](../examples/config.toml). It holds no
secrets, and unknown keys are refused, including any attempt to put a password
in it. The broker refuses the file, or any folder above it, if a non-root user
can write it, because a changed `imap_host` could send the password to another
server.

Top-level keys:

| Key | Default | Meaning |
|---|---|---|
| `outbox` | `~/mail-outbox` | The only folder the client reads attachments from. `~` is the home of the agent's user. Absolute or starting with `~/`. Create it with mode 0700. |
| `id_prefix` | `mcp` | Prefix of generated Message-IDs. Keep it stable: a repeated identical `save_draft` is detected by Message-ID. Lowercase letters, digits and `-`, at most 32 characters. |
| `[mailboxes.<key>]` | | One table per mailbox; at least one. |

The mailbox key names the mailbox on the command line, in message references
and in the systemd instance name. It is lowercase letters, digits and `-`,
starts with a letter, is at most 22 characters (so the unit's `DynamicUser`
name `sendless-<key>` fits systemd's 31-character limit), and is not `broker`.

Mailbox keys:

| Key | Default | Meaning |
|---|---|---|
| `address` | required | The mailbox address. Drafts use it as From unless a reply alias is chosen. |
| `imap_host` | required | IMAP server hostname. Implicit TLS (IMAPS) only; STARTTLS and plain IMAP are not supported. |
| `imap_port` | `993` | IMAP port. |
| `username` | `address` | IMAP login, if it differs from the address. |
| `socket` | `/run/sendless-mcp-<key>.sock` | The broker's Unix socket. Must match `ListenStream=` in the socket unit. Each mailbox needs its own. |
| `from_aliases` | `[]` | Up to 50 other From addresses that deliver to this mailbox and that any draft may use. See [Tools](tools.md#from-addresses). |
| `reply_aliases` | `[]` | Up to 50 other From addresses that deliver to this mailbox, for replies to mail addressed to them only. An address can be in one list, not both. See [Tools](tools.md#from-addresses). |

Each mailbox's IMAP password goes in a separate root-only file,
`/etc/sendless-mcp/<key>/imap-password`, holding only the password on one
line. Keep it out of shell history, as the Quick start does.

## MCP client setup

The client takes the mailbox key as its only argument. With a single mailbox
configured you can leave it out. Register one server per mailbox.

**Claude Code**:

```sh
claude mcp add --scope user work-mail -- /opt/sendless-mcp/bin/sendless-mcp work
```

or in `.mcp.json`:

```json
{
  "mcpServers": {
    "work-mail": {
      "command": "/opt/sendless-mcp/bin/sendless-mcp",
      "args": ["work"]
    }
  }
}
```

**Codex**, in `~/.codex/config.toml`:

```toml
[mcp_servers.work-mail]
command = "/opt/sendless-mcp/bin/sendless-mcp"
args = ["work"]
```

The client reads `/etc/sendless-mcp/config.toml` unless you pass `--config` or
set `SENDLESS_MCP_CONFIG`. It needs only the socket path and the outbox, and it
never reads the password.

Command line: `sendless-mcp [--config PATH] [--check] [MAILBOX] [broker]`.
`--check` validates the config and the selected mailbox, prints its address,
server, login name, socket and outbox, and exits. It does not contact the server
or test the password.

## systemd units

[examples/systemd/](../examples/systemd/) holds two template units. The
instance name is the mailbox key, for example `sendless-mcp@work.socket`.

- **`sendless-mcp@.socket`** listens on `/run/sendless-mcp-%i.sock`, owned by
  `root:sendless-mcp` with mode 0660. Only root and members of the
  `sendless-mcp` group can connect, so add the agent's user to that group.
  Anyone who can connect can use every tool on that mailbox. The socket uses
  `Accept=no`: the broker serves one connection at a time, which is what lets
  repeated identical draft saves deduplicate. Enable this unit, not the
  service.
- **`sendless-mcp@.service`** is the broker, started on the first connection.
  Do not enable or start it directly; it refuses to run without the socket
  that systemd passes it. It runs
  `/opt/sendless-mcp/bin/sendless-mcp --config /etc/sendless-mcp/config.toml %i broker`
  as a transient `DynamicUser` named `sendless-%i`, with no home and no login.
  `LoadCredential=imap-password:/etc/sendless-mcp/%i/imap-password` copies the
  root-only password file into a private credential directory that only this
  service can read.

The service is sandboxed (`ProtectSystem=strict`, `ProtectHome`,
`PrivateUsers`, a system-call filter, `RestrictAddressFamilies=AF_UNIX AF_INET
AF_INET6`, `MemoryMax=384M` and more). It scores 1.1 ("OK") with:

```sh
systemd-analyze security sendless-mcp@work.service
```

If you loosen it, keep `DynamicUser`, `LoadCredential` and `ProtectHome`. The
comments in the unit files explain each setting.

### Adding a mailbox

1. Add a `[mailboxes.<key>]` table to the config.
2. Store its password in `/etc/sendless-mcp/<key>/imap-password` (folder 0700).
3. `sudo systemctl enable --now sendless-mcp@<key>.socket`
4. Run `/opt/sendless-mcp/bin/sendless-mcp <key> --check` as the agent's user and register another
   MCP server with `<key>` as its argument.

## Troubleshooting

When the mail server can't be reached or refuses something, the agent only hears
"Mail connection or operation failed". The broker writes the kind of failure to
the system log, one line per failed call:

```sh
sudo journalctl -u sendless-mcp@work.service
```

```
sendless-mcp: work: list_inbox failed: the server refused the login (LoginRefused)
```

| The log says | Check |
|---|---|
| the server name could not be resolved | `imap_host`, and DNS on this machine. |
| the connection failed | `imap_port`, and firewalls. |
| no answer in time | `imap_host` and `imap_port`, and firewalls. The server may also be slow. |
| the server's TLS certificate was not accepted | `imap_host` must be a name on the certificate (code 62). Other common codes: 10 is expired, 18, 19 and 20 are an issuer this machine doesn't trust. |
| TLS failed | `imap_port` must be the port for implicit TLS, usually 993, not 143. |
| the server refused the login | The login name that `--check` prints, and the password file. Many providers need an app password. |
| the user name or password has characters that cannot be sent | Use a password with only ASCII characters. |

After changing the config or the password file, run
`sudo systemctl stop sendless-mcp@work.service`. The next call starts the broker
with the new values.

The line never holds the server's reply, mail content or the password.
