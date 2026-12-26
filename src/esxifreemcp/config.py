"""Configuration: which hosts, how to reach them, and what is allowed."""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from esxifreemcp.errors import EsxiError

ACCESS = ("read", "operate", "full")

EXAMPLE = """\
# esxifreemcp configuration. Add one [hosts.<name>] section per ESXi server.

[hosts.lab]
address = "192.0.2.10"
# user = "root"
# port = 22
# identity_file = "~/.ssh/esxi_rsa"

# What the model may do on this host:
#   "full"     everything, including creating and deleting VMs and host power (default)
#   "operate"  VM power and creating snapshots, but no creating, changing or deleting
#   "read"     look only
# access = "full"

# VMs that can be looked at but never changed, whatever the access level.
# protected_vms = ["pfsense", "vcenter"]

# Free ESXi allows at most 8 virtual CPUs per VM.
# max_vcpus = 8

# How many commands may run on the host at the same time.
# max_sessions = 4

# Send all commands over one SSH connection. Not available on Windows.
# share_connection = true

[server]
# Folders on this computer from which ISO, OVA and OVF files may be used.
# file_dirs = ["~/esxi-images"]

# "all" shows every tool to the model. "search" shows a few, and the model finds the
# others with find_tools, which keeps its context small.
# tools = "all"

# Appends one JSON line for every change that is made.
# audit_log = "~/esxifreemcp-audit.jsonl"
"""


@dataclass(frozen=True)
class HostConfig:
    name: str
    address: str
    user: str = "root"
    port: int = 22
    identity_file: str = ""
    access: str = "full"
    protected_vms: tuple[str, ...] = ()
    max_vcpus: int = 8
    max_sessions: int = 4
    share_connection: bool = True

    def allows(self, level: str) -> bool:
        return ACCESS.index(self.access) >= ACCESS.index(level)


@dataclass(frozen=True)
class Config:
    hosts: Mapping[str, HostConfig]
    file_dirs: tuple[Path, ...] = ()
    tools: str = "all"
    audit_log: Path | None = None
    ssh_command: tuple[str, ...] = ("ssh",)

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
    "max_sessions", "share_connection",
}  # fmt: skip
_SERVER_KEYS = {"file_dirs", "tools", "audit_log", "ssh_command"}


def _host(name: str, raw: Mapping[str, Any]) -> HostConfig:
    where = f"hosts.{name}"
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
    identity = str(raw.get("identity_file", ""))
    return HostConfig(
        name=name,
        address=address,
        user=user,
        port=int(raw.get("port", 22)),
        identity_file=str(Path(identity).expanduser()) if identity else "",
        access=access,
        protected_vms=tuple(str(v) for v in protected),
        max_vcpus=int(raw.get("max_vcpus", 8)),
        max_sessions=max(1, int(raw.get("max_sessions", 4))),
        share_connection=bool(raw.get("share_connection", True)),
    )


def parse(raw: Mapping[str, Any]) -> Config:
    try:
        hosts = {str(n): _host(str(n), body) for n, body in raw.get("hosts", {}).items()}
        server = raw.get("server", {})
        if unknown := (set(server) - _SERVER_KEYS) | (set(raw) - {"hosts", "server"}):
            raise EsxiError(f"unknown setting {', '.join(sorted(unknown))}")
        if not hosts:
            raise EsxiError("no hosts are configured, add a [hosts.<name>] section")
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


def load(path: Path | None = None) -> Config:
    """Read the file, or build a one-host setup from ESXI_* environment variables."""
    env = os.environ
    if path is None and env.get("ESXI_HOST"):
        host: dict[str, Any] = {"address": env["ESXI_HOST"]}
        for key, name in (
            ("user", "ESXI_USER"),
            ("port", "ESXI_PORT"),
            ("identity_file", "ESXI_IDENTITY_FILE"),
            ("access", "ESXI_ACCESS"),
        ):
            if env.get(name):
                host[key] = env[name]
        server: dict[str, Any] = {}
        if env.get("ESXI_FILE_DIRS"):
            server["file_dirs"] = env["ESXI_FILE_DIRS"].split(os.pathsep)
        if env.get("ESXI_TOOLS"):
            server["tools"] = env["ESXI_TOOLS"]
        return parse({"hosts": {"esxi": host}, "server": server})
    file = path or default_path()
    try:
        return parse(tomllib.loads(file.read_text(encoding="utf-8")))
    except FileNotFoundError as exc:
        raise EsxiError(f"{file} does not exist, create it with: esxifreemcp init") from exc
    except OSError as exc:
        raise EsxiError(f"cannot read {file}: {exc.strerror}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise EsxiError(f"cannot parse {file}: {exc}") from exc
