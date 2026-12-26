"""Configuration: which hosts, how to reach them, and what is allowed."""

from __future__ import annotations

import getpass
import json
import os
import re
import sys
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from esxifreemcp.errors import EsxiError

ACCESS = ("read", "operate", "full")

AUTH = ("ssh_key", "password", "keyboard_interactive")

EXAMPLE = """\
# esxifreemcp settings. The ESXi servers are in servers.json, next to this file.

[server]
# Folders on this computer from which ISO, OVA and OVF files may be used.
# file_dirs = ["~/esxi-images"]

# "all" shows every tool to the model. "search" shows a few, and the model finds the
# others with find_tools, which keeps its context small.
# tools = "all"

# Appends one JSON line for every change that is made.
# audit_log = "~/esxifreemcp-audit.jsonl"

# Only for "esxifreemcp serve --transport http".
[http]
# host = "127.0.0.1"
# port = 30031
# tls_cert = "/etc/esxifreemcp/server.crt"
# tls_key = "/etc/esxifreemcp/server.key"
"""

INVENTORY = """\
{
  "esxi1": {
    "ip": "192.0.2.10",
    "username": "root",
    "auth": {
      "type": "ssh_key",
      "private_key_path": "~/.ssh/esxi_rsa"
    }
  },
  "esxi2": {
    "ip": "192.0.2.11",
    "username": "root",
    "auth": {
      "type": "keyboard_interactive",
      "password_env": "ESXI2_PASSWORD"
    },
    "access": "operate",
    "protected_vms": ["firewall"]
  }
}
"""


@dataclass(frozen=True)
class HostConfig:
    name: str
    address: str
    user: str = "root"
    port: int = 22
    identity_file: str = ""
    auth: str = "ssh_key"
    password: str = field(default="", repr=False)
    access: str = "full"
    protected_vms: tuple[str, ...] = ()
    max_vcpus: int = 8
    max_sessions: int = 4
    share_connection: bool = True

    def allows(self, level: str) -> bool:
        return ACCESS.index(self.access) >= ACCESS.index(level)


@dataclass(frozen=True)
class HttpConfig:
    """Used by ``esxifreemcp serve --transport http``."""

    host: str = "127.0.0.1"
    port: int = 30031
    tls_cert: Path | None = None
    tls_key: Path | None = None
    tokens_file: Path = Path("tokens.json")


@dataclass(frozen=True)
class Config:
    hosts: Mapping[str, HostConfig]
    file_dirs: tuple[Path, ...] = ()
    tools: str = "all"
    audit_log: Path | None = None
    ssh_command: tuple[str, ...] = ("ssh",)
    http: HttpConfig = HttpConfig()

    def host(self, name: str | None) -> HostConfig:
        if not name:
            if len(self.hosts) == 1:
                return next(iter(self.hosts.values()))
            raise EsxiError(f"say which host: {', '.join(self.hosts)}")
        if name not in self.hosts:
            raise EsxiError(
                f"unknown host '{name}', the configured ones are: {', '.join(self.hosts)}"
            )
        return self.hosts[name]


_HOST_KEYS = {
    "address", "user", "port", "identity_file", "access", "protected_vms", "max_vcpus",
    "max_sessions", "share_connection", "auth",
}  # fmt: skip
_ALIASES = {"ip": "address", "username": "user"}
_SERVER_KEYS = {"file_dirs", "tools", "audit_log", "ssh_command"}


def _auth(where: str, raw: Mapping[str, Any]) -> tuple[str, str, str]:
    """How to log in: the kind, a private key and a password."""
    auth = raw.get("auth", {})
    known = {"type", "private_key_path", "password", "password_env"}
    if not isinstance(auth, Mapping) or (unknown := set(auth) - known):
        detail = f": unknown {', '.join(sorted(unknown))}" if isinstance(auth, Mapping) else ""
        raise EsxiError(f"{where}: auth is not valid{detail}")
    kind = str(auth.get("type", "ssh_key"))
    if kind not in AUTH:
        raise EsxiError(f"{where}: auth type must be one of {', '.join(AUTH)}")
    identity = str(auth.get("private_key_path") or raw.get("identity_file", ""))
    if kind == "ssh_key":
        if "password" in auth or "password_env" in auth:
            raise EsxiError(
                f"{where}: with ssh_key, the passphrase of the key belongs in ssh-agent"
            )
        return kind, identity, ""
    if identity:
        raise EsxiError(f"{where}: a private key needs the auth type ssh_key")
    password = str(auth.get("password", ""))
    if "password_env" in auth:
        password = os.environ.get(str(auth["password_env"]), "")
        if not password:
            raise EsxiError(f"{where}: the environment variable {auth['password_env']} is not set")
    if any(c in password for c in "\r\n\0"):
        raise EsxiError(f"{where}: the password contains a line break")
    return kind, "", password


def _host(name: str, raw: Mapping[str, Any]) -> HostConfig:
    where = f"host {name}"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
        raise EsxiError(f"{where}: a name takes letters, digits, dots, dashes and underscores")
    for alias, key in _ALIASES.items():
        if alias in raw:
            if key in raw:
                raise EsxiError(f"{where}: give either {alias} or {key}")
            raw = {key: raw[alias], **{k: v for k, v in raw.items() if k != alias}}
    if unknown := set(raw) - _HOST_KEYS:
        raise EsxiError(f"{where}: unknown setting {', '.join(sorted(unknown))}")
    address, user = str(raw.get("address", "")), str(raw.get("user", "root"))
    # A leading dash would be read by ssh as an option.
    if not address or address.startswith("-") or any(c.isspace() for c in address):
        raise EsxiError(f"{where}: address is missing or not valid")
    if not user or user.startswith("-") or "@" in user or any(c.isspace() for c in user):
        raise EsxiError(f"{where}: user is not valid")
    access = str(raw.get("access", "full"))
    if access not in ACCESS:
        raise EsxiError(f"{where}: access must be one of {', '.join(ACCESS)}")
    protected = raw.get("protected_vms", [])
    if not isinstance(protected, list):
        raise EsxiError(f"{where}: protected_vms must be a list of names")
    auth, identity, password = _auth(where, raw)
    return HostConfig(
        name=name,
        address=address,
        user=user,
        port=int(raw.get("port", 22)),
        identity_file=str(Path(identity).expanduser()) if identity else "",
        auth=auth,
        password=password,
        access=access,
        protected_vms=tuple(str(v) for v in protected),
        max_vcpus=int(raw.get("max_vcpus", 8)),
        max_sessions=max(1, int(raw.get("max_sessions", 4))),
        share_connection=bool(raw.get("share_connection", True)),
    )


def _http(raw: Mapping[str, Any]) -> HttpConfig:
    if unknown := set(raw) - {"host", "port", "tls_cert", "tls_key", "tokens_file"}:
        raise EsxiError(f"http: unknown setting {', '.join(sorted(unknown))}")

    def path(key: str) -> Path | None:
        return Path(str(raw[key])).expanduser() if raw.get(key) else None

    return HttpConfig(
        host=str(raw.get("host", "127.0.0.1")),
        port=int(raw.get("port", 30031)),
        tls_cert=path("tls_cert"),
        tls_key=path("tls_key"),
        tokens_file=path("tokens_file") or default_path().with_name("tokens.json"),
    )


def parse(raw: Mapping[str, Any]) -> Config:
    try:
        hosts = {str(n): _host(str(n), body) for n, body in raw.get("hosts", {}).items()}
        server = raw.get("server", {})
        if unknown := (set(server) - _SERVER_KEYS) | (set(raw) - {"hosts", "server", "http"}):
            raise EsxiError(f"unknown setting {', '.join(sorted(unknown))}")
        if not hosts:
            raise EsxiError("no hosts are configured, add them to servers.json")
        audit, tools = server.get("audit_log"), str(server.get("tools", "all"))
        folders = server.get("file_dirs", ["~/esxi-images"])
        if tools not in ("all", "search"):
            raise EsxiError("server: tools must be 'all' or 'search'")
        if not isinstance(folders, list):
            raise EsxiError("server: file_dirs must be a list of folders")
        return Config(
            hosts=hosts,
            file_dirs=tuple(Path(str(f)).expanduser().resolve() for f in folders),
            tools=tools,
            audit_log=Path(audit).expanduser() if audit else None,
            ssh_command=tuple(server.get("ssh_command", ["ssh"])),
            http=_http(raw.get("http", {})),
        )
    except EsxiError:
        raise
    except (TypeError, ValueError, AttributeError) as exc:
        raise EsxiError(f"invalid configuration: {exc}") from exc


def local_file(config: Config, name: str, suffixes: tuple[str, ...]) -> Path:
    """Find a file for the model, but only inside the folders the user has listed."""
    wanted = Path(name).expanduser()
    for folder in config.file_dirs:
        path = (wanted if wanted.is_absolute() else folder / wanted).resolve()
        if path.is_relative_to(folder) and path.is_file() and path.suffix.lower() in suffixes:
            return path
    raise EsxiError(
        f"no {' or '.join(suffixes)} file '{name}' in {', '.join(map(str, config.file_dirs))}. "
        "Folders are set with file_dirs in the configuration"
    )


def default_path() -> Path:
    if os.name == "nt" and os.environ.get("APPDATA"):
        return Path(os.environ["APPDATA"]) / "esxifreemcp" / "config.toml"
    base = os.environ.get("XDG_CONFIG_HOME") or "~/.config"
    return Path(base).expanduser() / "esxifreemcp" / "config.toml"


def default_inventory(path: Path | None = None) -> Path:
    return (path or default_path()).with_name("servers.json")


def read_inventory(file: Path) -> dict[str, Any]:
    """The ESXi servers from a JSON file, by name."""
    try:
        text = file.read_text(encoding="utf-8")
        hosts = json.loads(text)
    except OSError as exc:
        raise EsxiError(f"cannot read {file}: {exc.strerror}") from exc
    except ValueError as exc:
        # The message of the JSON parser gives a position, never the text itself.
        raise EsxiError(f"cannot parse {file}: {exc}") from exc
    if not isinstance(hosts, dict) or not all(isinstance(h, dict) for h in hosts.values()):
        raise EsxiError(f"{file} must hold one object per server, by name")
    secret = any("password" in (h.get("auth") or {}) for h in hosts.values())
    if secret and os.name != "nt" and file.stat().st_mode & 0o077:
        print(
            f"warning: {file} holds passwords and other users can read it. Run: chmod 600 {file}",
            file=sys.stderr,
        )
    return hosts


def _from_environment() -> dict[str, Any]:
    """One host, set up with ESXI_* variables."""
    env = os.environ
    host: dict[str, Any] = {"address": env["ESXI_HOST"]}
    for key, name in (
        ("user", "ESXI_USER"),
        ("port", "ESXI_PORT"),
        ("identity_file", "ESXI_IDENTITY_FILE"),
        ("access", "ESXI_ACCESS"),
    ):
        if env.get(name):
            host[key] = env[name]
    if env.get("ESXI_PASSWORD"):
        host["auth"] = {"type": "password", "password_env": "ESXI_PASSWORD"}
    server: dict[str, Any] = {}
    if env.get("ESXI_FILE_DIRS"):
        server["file_dirs"] = env["ESXI_FILE_DIRS"].split(os.pathsep)
    if env.get("ESXI_TOOLS"):
        server["tools"] = env["ESXI_TOOLS"]
    return {"hosts": {"esxi": host}, "server": server}


def load(path: Path | None = None, inventory: Path | None = None) -> Config:
    """Read the settings and the inventory. Either can be left out if the other has the hosts."""
    if path is None and inventory is None and os.environ.get("ESXI_HOST"):
        return parse(_from_environment())
    file, servers = path or default_path(), inventory or default_inventory(path)
    raw: dict[str, Any] = {}
    try:
        raw = tomllib.loads(file.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        if path or not servers.exists():
            missing = inventory or file
            raise EsxiError(f"{missing} does not exist. Start with: esxifreemcp init") from exc
    except OSError as exc:
        raise EsxiError(f"cannot read {file}: {exc.strerror}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise EsxiError(f"cannot parse {file}: {exc}") from exc
    if inventory or servers.exists():
        hosts = read_inventory(servers)
        if twice := set(hosts) & set(raw.get("hosts", {})):
            raise EsxiError(f"{', '.join(sorted(twice))}: in both {file.name} and {servers.name}")
        raw["hosts"] = {**raw.get("hosts", {}), **hosts}
    return parse(raw)


def load_http(path: Path | None = None) -> HttpConfig:
    """Only the settings for HTTP, which do not depend on any ESXi server."""
    file = path or default_path()
    try:
        return _http(tomllib.loads(file.read_text(encoding="utf-8")).get("http", {}))
    except FileNotFoundError:
        return _http({})
    except (OSError, ValueError, AttributeError) as exc:
        raise EsxiError(f"cannot read {file}: {exc}") from exc


def ask_passwords(config: Config) -> Config:
    """Ask on the terminal for the passwords that are neither in a file nor in a variable."""
    missing = [h for h in config.hosts.values() if h.auth != "ssh_key" and not h.password]
    if not missing:
        return config
    if not sys.stdin.isatty():
        raise EsxiError(
            f"no password for {', '.join(h.name for h in missing)}. Set password_env in its "
            "auth settings, or start this in a terminal to type it"
        )
    typed = {
        h.name: replace(h, password=getpass.getpass(f"Password for {h.user}@{h.name}: "))
        for h in missing
    }
    return replace(config, hosts={**config.hosts, **typed})
