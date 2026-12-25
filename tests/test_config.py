import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sendless_mcp import __version__, cli, config, core

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "config.toml"
MINIMAL = {"mailboxes": {"work": {"address": "me@example.com", "imap_host": "imap.example.com"}}}


def with_mailbox(**fields):
    return {"mailboxes": {"work": {**MINIMAL["mailboxes"]["work"], **fields}}}


class ParseTests(unittest.TestCase):
    def test_example_config_parses(self):
        parsed = config.load(str(EXAMPLE))
        self.assertGreaterEqual(len(parsed.mailboxes), 1)
        for key, mailbox in parsed.mailboxes.items():
            self.assertEqual(mailbox.key, key)
            self.assertTrue(mailbox.address.endswith(".example") or "example." in mailbox.address)

    def test_defaults(self):
        parsed = config.parse(MINIMAL)
        mailbox = parsed.mailbox()
        self.assertEqual((parsed.outbox, parsed.id_prefix), ("~/mail-outbox", "mcp"))
        self.assertEqual(mailbox, config.Mailbox("work", "me@example.com", "imap.example.com", 993,
                                                 "me@example.com", "/run/sendless-mcp-work.sock", ()))
        self.assertEqual(mailbox.domain, "example.com")

    def test_all_fields(self):
        parsed = config.parse({
            "outbox": "/srv/agent/outbox", "id_prefix": "acme-1",
            "mailboxes": {"sales-2": {
                "address": "sales@example.com", "imap_host": "mail.example.com", "imap_port": 1993,
                "username": "agent-login", "socket": "/run/mail/sales.sock",
                "reply_aliases": ["orders@example.net", "support@example.com"],
                "from_aliases": ["tenders@example.com"],
            }},
        })
        mailbox = parsed.mailbox("sales-2")
        self.assertEqual((mailbox.imap_port, mailbox.username, mailbox.socket),
                         (1993, "agent-login", "/run/mail/sales.sock"))
        self.assertEqual(mailbox.reply_aliases, ("orders@example.net", "support@example.com"))
        self.assertEqual(mailbox.from_aliases, ("tenders@example.com",))
        self.assertEqual(parsed.outbox_path(), Path("/srv/agent/outbox"))

    def test_refuses_invalid_documents(self):
        cases = {
            "unknown configuration keys": {**MINIMAL, "send": True},
            "password never goes": with_mailbox(password="hunter2"),
            "at least one": {"mailboxes": {}},
            "address is required": {"mailboxes": {"work": {"imap_host": "imap.example.com"}}},
            "imap_host is required": {"mailboxes": {"work": {"address": "me@example.com"}}},
            "must be a table": {"mailboxes": {"work": "me@example.com"}},
        }
        for address in ("Me <me@example.com>", "me@example.com, you@example.com", "me@example.com\r\nBcc: x@y.z",
                        "me", "@example.com", "mé@example.com", 7):
            cases[f"one plain email address {address!r}"] = with_mailbox(address=address)
        for host in ("imap.example.com/x", "-imap.example.com", "imap..example.com", "", "imap example", 5):
            cases[f"hostname {host!r}"] = with_mailbox(imap_host=host)
        for port in (0, 65536, "993", True, 993.0):
            cases[f"port number {port!r}"] = with_mailbox(imap_port=port)
        for username in ("", "a b", "a\nb", 3):
            cases[f"login name {username!r}"] = with_mailbox(username=username)
        for socket in ("run/x.sock", "/run/../etc/x", "/run/x sock", ""):
            cases[f"absolute path {socket!r}"] = with_mailbox(socket=socket)
        for aliases in ("a@example.com", ["me@example.com"], ["a@example.com", "a@example.com"], ["A <a@example.com>"]):
            cases[f"reply_aliases {aliases!r}"] = with_mailbox(reply_aliases=aliases)
            cases[f"from_aliases {aliases!r}"] = with_mailbox(from_aliases=aliases)
        cases["not both"] = with_mailbox(reply_aliases=["a@example.com"], from_aliases=["a@example.com"])
        for outbox in ("mail-outbox", "~other/outbox", "", 1):
            cases[f"outbox {outbox!r}"] = {**MINIMAL, "outbox": outbox}
        for prefix in ("", "UPPER", "a b", "a" * 33, "-x"):
            cases[f"id_prefix {prefix!r}"] = {**MINIMAL, "id_prefix": prefix}
        for key in ("Work", "a:b", "1abc", "broker", "a" * 23, "a/b", "", "a b"):
            cases[f"mailbox key {key!r}"] = {"mailboxes": {key: MINIMAL["mailboxes"]["work"]}}
        cases["own socket"] = {"mailboxes": {
            "a": {"address": "a@example.com", "imap_host": "imap.example.com", "socket": "/run/x.sock"},
            "b": {"address": "b@example.com", "imap_host": "imap.example.com", "socket": "/run/x.sock"},
        }}
        for name, data in cases.items():
            with self.subTest(case=name), self.assertRaises(config.ConfigError):
                config.parse(data)

    def test_longest_mailbox_key(self):
        key = "a" * 22
        self.assertEqual(config.parse({"mailboxes": {key: MINIMAL["mailboxes"]["work"]}}).mailbox().key, key)

    def test_mailbox_selection(self):
        two = config.parse({"mailboxes": {
            "a": {"address": "a@example.com", "imap_host": "imap.example.com"},
            "b": {"address": "b@example.com", "imap_host": "imap.example.com"},
        }})
        with self.assertRaisesRegex(config.ConfigError, "Name the mailbox to use: a, b"):
            two.mailbox()
        with self.assertRaisesRegex(config.ConfigError, "Unknown mailbox"):
            two.mailbox("c")
        self.assertEqual(two.mailbox("b").address, "b@example.com")
        self.assertEqual(config.parse(MINIMAL).mailbox().key, "work")

    def test_outbox_expands_the_callers_home(self):
        with patch.dict(os.environ, {"HOME": "/home/agent"}):
            self.assertEqual(config.parse(MINIMAL).outbox_path(), Path("/home/agent/mail-outbox"))


class LoadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        os.chmod(self.dir, 0o755)
        self.path = self.dir / "config.toml"
        self.path.write_text('[mailboxes.work]\naddress = "me@example.com"\nimap_host = "imap.example.com"\n')
        os.chmod(self.path, 0o644)

    def test_loads_a_file_and_honours_the_environment_variable(self):
        self.assertEqual(config.load(str(self.path)).mailbox().address, "me@example.com")
        with patch.dict(os.environ, {config.CONFIG_ENV: str(self.path)}):
            self.assertEqual(config.load().mailbox().key, "work")

    def test_refuses_missing_links_folders_large_and_invalid_files(self):
        link = self.dir / "link.toml"
        link.symlink_to(self.path)
        large = self.dir / "large.toml"
        large.write_text("# " + "x" * config.CONFIG_BYTES_LIMIT + "\n")
        broken = self.dir / "broken.toml"
        broken.write_text("[mailboxes.work\n")
        binary = self.dir / "binary.toml"
        binary.write_bytes(b"\xff\xfe")
        for path, message in ((self.dir / "missing.toml", "Cannot open"), (link, "Cannot open"),
                              (self.dir, "Cannot open|not a regular file"), (large, "larger than"),
                              (broken, "not valid TOML"), (binary, "not valid TOML")):
            with self.subTest(path=path.name), self.assertRaisesRegex(config.ConfigError, message):
                config.load(str(path))

    def open_below_tmp(self, path, owner):
        """open_trusted, but walking from the test folder instead of from /."""
        parts = Path(path).relative_to(self.dir).parts
        return config.walk_trusted(os.open(self.dir, config.DIRECTORY_FLAGS), parts, owner, path)

    def test_broker_refuses_a_config_others_could_change(self):
        owner = os.getuid()
        with patch.object(config, "open_trusted", self.open_below_tmp):
            self.assertEqual(config.load(str(self.path), trusted_owner=owner).mailbox().key, "work")
            for mode in (0o664, 0o646):
                os.chmod(self.path, mode)
                with self.subTest(mode=oct(mode)), self.assertRaisesRegex(config.ConfigError, "owned by root"):
                    config.load(str(self.path), trusted_owner=owner)
            os.chmod(self.path, 0o644)
            if owner != 0:
                with self.assertRaisesRegex(config.ConfigError, "owned by root"):
                    config.load(str(self.path), trusted_owner=0)
        # Without the trusted owner the client accepts the same file.
        os.chmod(self.path, 0o664)
        self.assertEqual(config.load(str(self.path)).mailbox().key, "work")

    def test_broker_refuses_writable_or_linked_folders(self):
        owner = os.getuid()
        sub = self.dir / "sub"
        sub.mkdir()
        nested = sub / "config.toml"
        nested.write_bytes(self.path.read_bytes())
        nested.chmod(0o644)
        (self.dir / "link").symlink_to(sub)
        with patch.object(config, "open_trusted", self.open_below_tmp):
            for mode in (0o777, 0o775, 0o757):
                sub.chmod(mode)
                with self.subTest(mode=oct(mode)), self.assertRaisesRegex(config.ConfigError, "Every folder above"):
                    config.load(str(nested), trusted_owner=owner)
            sub.chmod(0o755)
            self.assertEqual(config.load(str(nested), trusted_owner=owner).mailbox().key, "work")
            with self.assertRaisesRegex(config.ConfigError, "symlinks"):
                config.load(str(self.dir / "link" / "config.toml"), trusted_owner=owner)

            # A checked folder swapped for a link to a writable one just before it is opened.
            evil = self.dir / "evil"
            evil.mkdir()
            evil.chmod(0o777)
            (evil / "config.toml").write_bytes(self.path.read_bytes())
            real_open = os.open

            def racing_open(path, flags, mode=0o777, *, dir_fd=None):
                if path == "sub" and dir_fd is not None:
                    sub.rename(self.dir / "sub-old")
                    sub.symlink_to(evil)
                return real_open(path, flags, mode, dir_fd=dir_fd)

            with patch.object(config.os, "open", racing_open), \
                    self.assertRaisesRegex(config.ConfigError, "symlinks"):
                config.load(str(nested), trusted_owner=owner)

    def test_walk_from_root_checks_real_folders(self):
        hostname = Path("/etc/hostname")
        if hostname.is_symlink() or not hostname.is_file() or os.stat(hostname).st_uid != 0:
            self.skipTest("needs a root-owned /etc/hostname")
        # The walk from / passes for a root-owned file; it then fails only as TOML.
        with self.assertRaises(config.ConfigError) as caught:
            config.load(str(hostname), trusted_owner=0)
        self.assertNotIn("owned by root", str(caught.exception))
        temproot = Path(tempfile.gettempdir()).resolve()
        if os.stat(temproot).st_mode & 0o002:
            with self.assertRaisesRegex(config.ConfigError, "Every folder above"):
                config.load(str(self.path), trusted_owner=os.getuid())


class UseTests(unittest.TestCase):
    def tearDown(self):
        core.MAILBOX, core.OUTBOX, core.ID_PREFIX = self.saved

    def setUp(self):
        self.saved = core.MAILBOX, core.OUTBOX, core.ID_PREFIX

    def test_client_and_broker_settings(self):
        parsed = config.parse({**with_mailbox(reply_aliases=["orders@example.net"]),
                               "outbox": "/srv/outbox", "id_prefix": "acme"})
        mailbox = core.use(parsed, client=True)
        self.assertEqual((core.MAILBOX, core.OUTBOX, core.ID_PREFIX), (mailbox, Path("/srv/outbox"), "acme"))
        tools = core.tool_specs()
        for name in core.DRAFT_WRITES:
            self.assertEqual(tools[name]["inputSchema"]["properties"]["from_address"]["enum"],
                             ["me@example.com", "orders@example.net"])
        self.assertIn("/srv/outbox/", tools["save_draft"]["inputSchema"]["properties"]["attachments"]["description"])
        self.assertEqual(core.mcp_request({"method": "initialize"})["serverInfo"]["name"], "work-mail")
        core.use(parsed, "work", client=False)
        self.assertIsNone(core.OUTBOX)

    def test_from_aliases_alone_offer_from_address(self):
        core.use(config.parse(with_mailbox(from_aliases=["tenders@example.com"])), client=False)
        sender = core.tool_specs()["save_draft"]["inputSchema"]["properties"]["from_address"]
        self.assertEqual(sender["enum"], ["me@example.com", "tenders@example.com"])
        self.assertIn("tenders@example.com can be used on any draft", sender["description"])
        core.validate("save_draft", {"to": "a@example.com", "subject": "s", "body": "b",
                                     "from_address": "tenders@example.com"})

    def test_mailbox_without_aliases_refuses_from_address(self):
        core.use(config.parse(MINIMAL), client=False)
        self.assertNotIn("from_address", core.tool_specs()["save_draft"]["inputSchema"]["properties"])
        with self.assertRaises(core.MailError):
            core.validate("save_draft", {"to": "a@example.com", "subject": "s", "body": "b",
                                         "reply_to": "work:10:2", "from_address": "orders@example.net"})


class ReadmeTests(unittest.TestCase):
    def test_quick_start_installs_this_version(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"--branch (\S+)", readme), [f"v{__version__}"])


class CliTests(unittest.TestCase):
    def setUp(self):
        self.saved = core.MAILBOX, core.OUTBOX, core.ID_PREFIX
        self.addCleanup(self.restore)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name, "config.toml")
        self.path.write_text('outbox = "/srv/outbox"\n[mailboxes.work]\naddress = "me@example.com"\n'
                             'imap_host = "imap.example.com"\n')

    def restore(self):
        core.MAILBOX, core.OUTBOX, core.ID_PREFIX = self.saved

    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_check_reports_the_selected_mailbox(self):
        code, out, _ = self.main("--config", str(self.path), "--check")
        self.assertEqual(code, 0)
        self.assertIn("work: me@example.com via imap.example.com:993, socket /run/sendless-mcp-work.sock", out)
        self.assertIn("outbox /srv/outbox", out)
        code, _, err = self.main("--config", str(self.path), "other", "--check")
        self.assertEqual(code, 2)
        self.assertIn("Unknown mailbox", err)

    @unittest.skipIf(os.getuid() == 0, "root owns every file it creates")
    def test_broker_refuses_a_config_owned_by_the_caller(self):
        for argv in (("work", "broker"), ("broker",)):
            with self.subTest(argv=argv):
                code, _, err = self.main("--config", str(self.path), *argv, "--check")
                self.assertEqual(code, 2)
                self.assertIn("owned by root", err)

    def test_broker_needs_systemd_socket_activation(self):
        def open_plain(path, owner):
            return os.open(path, config.FILE_FLAGS)

        with patch.object(config, "open_trusted", open_plain), patch.object(config, "trusted", return_value=True), \
                patch.dict(os.environ, {"LISTEN_FDS": "", "LISTEN_PID": ""}):
            with self.assertRaisesRegex(SystemExit, "systemd socket"):
                self.main("--config", str(self.path), "broker")

    def test_stdio_client_speaks_mcp_without_a_broker(self):
        lines = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_inbox", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 4, "method": "resources/list"},
        ]
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
        done = subprocess.run([sys.executable, "-m", "sendless_mcp", "--config", str(self.path)],
                              input="".join(json.dumps(line) + "\n" for line in lines), capture_output=True,
                              text=True, env=env, timeout=30, check=True)
        replies = [json.loads(line) for line in done.stdout.splitlines()]
        self.assertEqual([reply["id"] for reply in replies], [1, 2, 3, 4])
        self.assertEqual(replies[0]["result"]["serverInfo"]["name"], "work-mail")
        names = {tool["name"] for tool in replies[1]["result"]["tools"]}
        self.assertEqual(names, {"list_inbox", "read_message", "save_draft", "update_draft", "search_sent",
                                 "search_drafts", "set_read", "set_junk"})
        self.assertTrue(replies[2]["result"]["isError"])
        self.assertIn("broker for me@example.com is unavailable", replies[2]["result"]["content"][0]["text"])
        self.assertEqual(replies[3]["error"]["code"], -32601)
