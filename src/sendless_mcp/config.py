"""Load and check the TOML configuration shared by the MCP client and the broker.

The file holds no secrets. The IMAP password reaches only the broker, through
systemd's credential directory. Unknown keys are refused, so a password put
in the config by mistake is rejected rather than silently read.
"""

import os
import re
import stat
import tomllib
from email.errors import HeaderParseError
from email.headerregistry import Address
from pathlib import Path
from typing import NamedTuple

DEFAULT_CONFIG = "/etc/sendless-mcp/config.toml"
CONFIG_ENV = "SENDLESS_MCP_CONFIG"
CONFIG_BYTES_LIMIT = 65_536
# Mailbox keys appear in message references, socket paths and systemd instance
# names, so they contain no ':' or '/'. At most 22 characters keeps the example
# unit's DynamicUser name, sendless-<key>, within systemd's 31-character limit.
KEY = re.compile(r"[a-z][a-z0-9-]{0,21}")
ID_PREFIX = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
HOSTNAME = re.compile(rf"(?=.{{1,253}}$){LABEL}(?:\.{LABEL})*")
SOCKET_PATH = re.compile(r"/[A-Za-z0-9._/-]{1,100}")
TOP_KEYS = {"outbox", "id_prefix", "mailboxes"}
MAILBOX_KEYS = {"address", "imap_host", "imap_port", "username", "socket", "reply_aliases", "from_aliases"}
DEFAULT_OUTBOX = "~/mail-outbox"
DEFAULT_ID_PREFIX = "mcp"


class ConfigError(Exception):
    """The configuration file is missing, unsafe or invalid."""


class Mailbox(NamedTuple):
    key: str
    address: str
    imap_host: str
    imap_port: int = 993
    username: str = ""
    socket: str = ""
    reply_aliases: tuple = ()
    from_aliases: tuple = ()

    @property
    def domain(self):
        return self.address.split("@", 1)[1]


class Config(NamedTuple):
    outbox: str
    id_prefix: str
    mailboxes: dict

    def outbox_path(self):
        """The outbox as an absolute path, with '~' expanded for the calling user."""
        path = Path(self.outbox).expanduser()
        if not path.is_absolute():
            raise ConfigError("outbox must be an absolute path or start with '~/'.")
        return path

    def mailbox(self, key=None):
        if key is None:
            if len(self.mailboxes) != 1:
                raise ConfigError("Name the mailbox to use: " + ", ".join(sorted(self.mailboxes)) + ".")
            return next(iter(self.mailboxes.values()))
        if key not in self.mailboxes:
            raise ConfigError(f"Unknown mailbox {key!r}.")
        return self.mailboxes[key]


def plain_address(value):
    """Whether value is one bare ASCII address such as user@example.com."""
    if not isinstance(value, str) or len(value) > 254 or not value.isascii():
        return False
    if re.search(r"[\s\x00-\x1f\x7f]", value):
        return False
    try:
        address = Address(addr_spec=value)
    except (ValueError, IndexError, HeaderParseError):
        return False
    return bool(address.username and address.domain) and address.addr_spec == value


def parse_mailbox(key, table):
    if not isinstance(key, str) or not KEY.fullmatch(key) or key == "broker":
        raise ConfigError(f"Mailbox key {key!r} must be lowercase letters, digits and '-', "
                          "starting with a letter, at most 22 characters, and not 'broker'.")
    where = f"mailboxes.{key}"
    if not isinstance(table, dict):
        raise ConfigError(f"{where} must be a table.")
    unknown = table.keys() - MAILBOX_KEYS
    if unknown:
        raise ConfigError(f"{where} has unknown keys: {', '.join(sorted(unknown))}. "
                          "The IMAP password never goes in this file.")
    for name in ("address", "imap_host"):
        if name not in table:
            raise ConfigError(f"{where}.{name} is required.")
    address = table["address"]
    if not plain_address(address):
        raise ConfigError(f"{where}.address must be one plain email address.")
    host = table["imap_host"]
    if not isinstance(host, str) or not HOSTNAME.fullmatch(host):
        raise ConfigError(f"{where}.imap_host must be a hostname.")
    port = table.get("imap_port", 993)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ConfigError(f"{where}.imap_port must be a port number.")
    username = table.get("username", address)
    if not isinstance(username, str) or not 1 <= len(username) <= 254 or re.search(r"[\s\x00-\x1f\x7f]", username):
        raise ConfigError(f"{where}.username must be a nonempty login name without spaces.")
    socket = table.get("socket", f"/run/sendless-mcp-{key}.sock")
    if not isinstance(socket, str) or not SOCKET_PATH.fullmatch(socket) or "/../" in socket + "/":
        raise ConfigError(f"{where}.socket must be an absolute path.")
    reply_aliases = alias_list(table, "reply_aliases", where, address)
    from_aliases = alias_list(table, "from_aliases", where, address)
    if set(reply_aliases) & set(from_aliases):
        raise ConfigError(f"{where}: an address can be in reply_aliases or from_aliases, not both.")
    return Mailbox(key, address, host, port, username, socket, reply_aliases, from_aliases)


def alias_list(table, name, where, address):
    """The checked addresses of one alias list, in config order."""
    aliases = table.get(name, [])
    if not isinstance(aliases, list) or len(aliases) > 50:
        raise ConfigError(f"{where}.{name} must be a list of at most 50 addresses.")
    for alias in aliases:
        if not plain_address(alias):
            raise ConfigError(f"{where}.{name} must hold plain email addresses.")
    if len(set(aliases)) != len(aliases) or address in aliases:
        raise ConfigError(f"{where}.{name} must be distinct and differ from address.")
    return tuple(aliases)


def parse(data):
    """A checked Config from the parsed TOML document."""
    if not isinstance(data, dict):
        raise ConfigError("The configuration must be a TOML document.")
    unknown = data.keys() - TOP_KEYS
    if unknown:
        raise ConfigError(f"Unknown configuration keys: {', '.join(sorted(unknown))}.")
    outbox = data.get("outbox", DEFAULT_OUTBOX)
    if (not isinstance(outbox, str) or "\x00" in outbox or len(outbox) > 1024
            or not (outbox.startswith("/") or outbox.startswith("~/"))):
        raise ConfigError("outbox must be an absolute path or start with '~/'.")
    id_prefix = data.get("id_prefix", DEFAULT_ID_PREFIX)
    if not isinstance(id_prefix, str) or not ID_PREFIX.fullmatch(id_prefix):
        raise ConfigError("id_prefix must be lowercase letters, digits and '-', at most 32 characters.")
    tables = data.get("mailboxes")
    if not isinstance(tables, dict) or not tables:
        raise ConfigError("Configure at least one [mailboxes.<key>] table.")
    mailboxes = {key: parse_mailbox(key, table) for key, table in tables.items()}
    sockets = [mailbox.socket for mailbox in mailboxes.values()]
    if len(set(sockets)) != len(sockets):
        raise ConfigError("Each mailbox needs its own socket.")
    return Config(outbox, id_prefix, mailboxes)


def trusted(info, owner):
    """Owned by root (or owner) and writable by nobody else."""
    return info.st_uid in (0, owner) and not stat.S_IMODE(info.st_mode) & 0o022


DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK


def walk_trusted(directory, parts, owner, path):
    """Open parts below the open folder directory, checking each opened folder.

    Each step is an openat() with O_NOFOLLOW from the folder already checked,
    so a folder cannot be swapped between its check and its use. Symlinks in
    the path are refused. Closes directory; returns the file's descriptor.
    """
    try:
        for part in parts[:-1]:
            if not trusted(os.fstat(directory), owner):
                raise ConfigError(f"Every folder above {path} must be owned by root and not "
                                  "writable by others, because it holds the broker's configuration.")
            try:
                following = os.open(part, DIRECTORY_FLAGS, dir_fd=directory)
            except OSError as error:
                raise ConfigError(f"Cannot open {part!r} on the way to {path}: {error.strerror}. "
                                  "The broker's configuration path may not contain symlinks.") from None
            os.close(directory)
            directory = following
        if not trusted(os.fstat(directory), owner):
            raise ConfigError(f"Every folder above {path} must be owned by root and not "
                              "writable by others, because it holds the broker's configuration.")
        try:
            return os.open(parts[-1], FILE_FLAGS, dir_fd=directory)
        except OSError as error:
            raise ConfigError(f"Cannot open the configuration {path}: {error.strerror}.") from None
    finally:
        os.close(directory)


def open_trusted(path, owner):
    """Open an absolute or relative path from / through a checked chain of folders."""
    absolute = os.path.abspath(path)
    parts = Path(absolute).parts[1:]
    if not parts:
        raise ConfigError(f"The configuration {path} is not a regular file.")
    return walk_trusted(os.open("/", DIRECTORY_FLAGS), parts, owner, path)


def load(path=None, *, trusted_owner=None):
    """Read and check the configuration file.

    The broker passes trusted_owner=0: a config that another user could change
    could point the broker, and its password, at a different IMAP server.
    """
    path = path or os.environ.get(CONFIG_ENV) or DEFAULT_CONFIG
    if trusted_owner is not None:
        descriptor = open_trusted(path, trusted_owner)
    else:
        try:
            descriptor = os.open(path, FILE_FLAGS)
        except OSError as error:
            raise ConfigError(f"Cannot open the configuration {path}: {error.strerror}.") from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise ConfigError(f"The configuration {path} is not a regular file.")
        if trusted_owner is not None and not trusted(info, trusted_owner):
            raise ConfigError(f"The configuration {path} must be owned by root and not writable by others.")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            raw = stream.read(CONFIG_BYTES_LIMIT + 1)
    finally:
        os.close(descriptor)
    if len(raw) > CONFIG_BYTES_LIMIT:
        raise ConfigError(f"The configuration {path} is larger than {CONFIG_BYTES_LIMIT} bytes.")
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError) as error:
        raise ConfigError(f"The configuration {path} is not valid TOML: {error}") from None
    return parse(data)
