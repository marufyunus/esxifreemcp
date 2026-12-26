"""Parsers for what ESXi prints. All of its text output is meant for people."""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from typing import Any

_VM_LINE = re.compile(
    r"^(\d+)\s+(.+?)\s+\[([^\]]+)\]\s(.+?\.vmt?x)\s+(\S+)\s+(vmx-\d+)(?:\s+(.*))?$"
)


@dataclass(frozen=True)
class VmEntry:
    id: int
    name: str
    datastore: str
    file: str
    guest_os: str
    hardware: int

    @property
    def path(self) -> str:
        return f"/vmfs/volumes/{self.datastore}/{self.file}"

    @property
    def folder(self) -> str:
        return self.path.rpartition("/")[0]


def parse_vms(text: str) -> list[VmEntry]:
    """``vim-cmd vmsvc/getallvms``. Notes can span lines, which are ignored."""
    found = []
    for line in text.splitlines():
        match = _VM_LINE.match(line)
        if match:
            hardware = int(match[6].removeprefix("vmx-"))
            found.append(VmEntry(int(match[1]), match[2], match[3], match[4], match[5], hardware))
    return found


_STATES = {"Powered on": "on", "Powered off": "off", "Suspended": "suspended"}


def parse_power(text: str) -> str:
    for line in text.splitlines():
        if line.strip() in _STATES:
            return _STATES[line.strip()]
    return "unknown"


_TOKEN = re.compile(
    r"""\s*(?:
        "(?P<text>(?:[^"\\]|\\.)*)" | '(?P<ref>[^']*)' | (?P<type>\([\w.\[\]]+\)) |
        (?P<mark>[{}\[\],=]) | (?P<unset><unset>) | (?P<word>[^\s{}\[\],=]+)
    )""",
    re.X | re.S,
)


def parse_object(text: str) -> Any:
    """Read the object notation of ``vim-cmd vmsvc/get.summary`` and its siblings.

    It looks like ``(vim.vm.Summary) { runtime = (vim.vm.RuntimeInfo) { ... } }``.
    Type names are dropped, structures become dicts and arrays become lists.
    """
    start = re.search(r"^\s*\(", text, re.M)
    if not start:
        raise ValueError("no object found in the output")
    tokens = [m for m in _TOKEN.finditer(text, start.start())]
    position = 0

    def peek() -> str | None:
        return tokens[position]["mark"] if position < len(tokens) else None

    def advance() -> re.Match[str]:
        nonlocal position
        if position >= len(tokens):
            raise ValueError("the output ends in the middle of an object")
        position += 1
        return tokens[position - 1]

    def value() -> Any:
        token = advance()
        if token["type"]:
            # "(type) null" and "(type) { ... }" both occur.
            return value()
        if token["mark"] == "{":
            fields: dict[str, Any] = {}
            while peek() != "}":
                key = advance()
                if key["mark"] == ",":
                    continue
                if not key["word"] or advance()["mark"] != "=":
                    raise ValueError("expected a field name")
                fields[key["word"]] = value()
            advance()
            return fields
        if token["mark"] == "[":
            items = []
            while peek() != "]":
                if peek() == ",":
                    advance()
                else:
                    items.append(value())
            advance()
            return items
        if token["text"] is not None:
            return re.sub(r"\\(.)", r"\1", token["text"])
        if token["ref"] is not None:
            return token["ref"]
        if token["unset"]:
            return None
        word = token["word"]
        if word in ("true", "false"):
            return word == "true"
        if word in ("null", None):
            return None
        return int(word) if re.fullmatch(r"-?\d+", word) else word

    return value()


@dataclass
class Snapshot:
    id: int
    name: str
    created: str = ""
    state: str = ""
    children: list[Snapshot] = field(default_factory=list)


def parse_snapshots(text: str) -> list[Snapshot]:
    """``vim-cmd vmsvc/snapshot.get``. The number of dashes gives the depth."""
    roots: list[Snapshot] = []
    open_at: dict[int, Snapshot] = {}
    name = ""
    current: Snapshot | None = None
    for line in text.splitlines():
        match = re.match(r"^(-*)(?:\|)?-*Snapshot ([\w ]+?)\s*: ?(.*)$", line)
        if not match:
            continue
        depth, label, content = len(match[1]), match[2], match[3].strip()
        if label == "Name":
            name = content
        elif label == "Id":
            current = Snapshot(int(content), name)
            for deeper in [d for d in open_at if d >= depth]:
                del open_at[deeper]
            parent = open_at[max(open_at)] if open_at else None
            (parent.children if parent else roots).append(current)
            open_at[depth] = current
        elif current and label == "Created On":
            current.created = content
        elif current and label == "State":
            current.state = content
    return roots


def flatten(snapshots: list[Snapshot]) -> list[Snapshot]:
    return [s for root in snapshots for s in (root, *flatten(root.children))]


def parse_csv(text: str) -> list[dict[str, str]]:
    """``esxcli --formatter=csv``. Every row ends with a stray comma."""
    rows = csv.DictReader(io.StringIO(text.strip()))
    return [{k: v or "" for k, v in row.items() if k} for row in rows]


_VMX_LINE = re.compile(r'^\s*([^#\s=][^=]*?)\s*=\s*"(.*)"\s*$')


class Vmx:
    """A .vmx file. Keys are matched without regard to case, as ESXi does."""

    def __init__(self, pairs: dict[str, object] | None = None) -> None:
        self._data: dict[str, tuple[str, str]] = {}
        for key, value in (pairs or {}).items():
            self[key] = value

    @classmethod
    def parse(cls, text: str) -> Vmx:
        vmx = cls()
        for line in text.splitlines():
            match = _VMX_LINE.match(line)
            if match:
                decoded = re.sub(r"\|([0-9A-Fa-f]{2})", lambda m: chr(int(m[1], 16)), match[2])
                vmx[match[1]] = decoded
        return vmx

    def render(self) -> str:
        def encode(value: str) -> str:
            return re.sub(r'[|"#\x00-\x1f]', lambda m: f"|{ord(m[0]):02X}", value)

        return "".join(f'{key} = "{encode(value)}"\n' for key, value in self._data.values())

    def __setitem__(self, key: str, value: object) -> None:
        old = self._data.get(key.lower())
        self._data[key.lower()] = (old[0] if old else key, str(value))

    def __getitem__(self, key: str) -> str:
        return self._data[key.lower()][1]

    def __contains__(self, key: str) -> bool:
        return key.lower() in self._data

    def get(self, key: str, default: str = "") -> str:
        return self._data.get(key.lower(), ("", default))[1]

    def drop(self, pattern: str) -> None:
        wanted = re.compile(pattern, re.I)
        for key in [k for k in self._data if wanted.fullmatch(k)]:
            del self._data[key]

    def is_true(self, key: str) -> bool:
        return self.get(key).upper() == "TRUE"

    def disks(self) -> dict[str, str]:
        """Attached hard disks, as device name to file name."""
        found = {}
        for key, (_, value) in self._data.items():
            match = re.fullmatch(r"((?:scsi|sata|ide|nvme)\d+:\d+)\.filename", key)
            if not match or not value.lower().endswith(".vmdk"):
                continue
            present = self.get(f"{match[1]}.present", "TRUE").upper()
            if present == "TRUE" and "cdrom" not in self.get(f"{match[1]}.deviceType").lower():
                found[match[1]] = value
        return found

    def cdrom(self) -> str | None:
        """Device name of the first CD drive."""
        for key in self._data:
            match = re.fullmatch(r"((?:sata|ide)\d+:\d+)\.devicetype", key)
            if match and "cdrom" in self.get(key).lower():
                return match[1]
        return None


def disk_gigabytes(descriptor: str) -> float:
    """Size of a virtual disk from its .vmdk descriptor. A sector has 512 bytes."""
    sectors = [int(n) for n in re.findall(r"^(?:RW|RDONLY|NOACCESS)\s+(\d+)\s", descriptor, re.M)]
    if not sectors:
        raise ValueError("not a disk descriptor")
    return round(sum(sectors) * 512 / 2**30, 2)
