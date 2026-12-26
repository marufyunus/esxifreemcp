"""Read OVA and OVF packages.

An OVF package is an XML description with disk images beside it. An OVA is the same
in one tar file. This reads what is needed to rebuild the VM on a host: hardware,
disks, networks and the properties that an appliance wants to be asked for.
"""

from __future__ import annotations

import gzip
import hashlib
import re
import tarfile
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import IO, Any, cast
from xml.sax.saxutils import quoteattr

from esxifreemcp.errors import EsxiError

CHUNK = 1 << 20
SPARSE_MAGIC = b"KDMV"


@dataclass(frozen=True)
class DiskImage:
    id: str
    capacity_gb: float
    file: str = ""  # empty for a blank disk
    file_bytes: int = 0
    populated_bytes: int = 0
    gzipped: bool = False


@dataclass(frozen=True)
class Slot:
    """Where a disk is attached: 'scsi', 0, 1 stands for scsi0:1."""

    disk: str
    bus: str
    controller: int
    unit: int


@dataclass(frozen=True)
class Property:
    key: str
    kind: str
    label: str
    default: str
    configurable: bool


@dataclass
class Package:
    path: Path
    name: str = ""
    product: str = ""
    cpus: int = 1
    memory_mb: int = 1024
    guest_os: str = "other-64"
    firmware: str = "bios"
    hardware: int = 0
    controllers: dict[tuple[str, int], str] = field(default_factory=dict)
    disks: dict[str, DiskImage] = field(default_factory=dict)
    slots: list[Slot] = field(default_factory=list)
    nics: list[tuple[str, str]] = field(default_factory=list)  # network, model
    properties: list[Property] = field(default_factory=list)
    transports: list[str] = field(default_factory=list)
    license: str = ""
    checksums: dict[str, tuple[str, str]] = field(default_factory=dict)

    @property
    def networks(self) -> list[str]:
        return list(dict.fromkeys(network for network, _ in self.nics))

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "product": self.product,
            "cpus": self.cpus,
            "memory_mb": self.memory_mb,
            "guest_os": self.guest_os,
            "firmware": self.firmware,
            "disks": [
                {
                    "size_gb": self.disks[slot.disk].capacity_gb,
                    "download_gb": round(self.disks[slot.disk].file_bytes / 2**30, 2),
                    "device": f"{slot.bus}{slot.controller}:{slot.unit}",
                }
                for slot in self.slots
            ],
            "networks": self.networks,
            "properties": [
                {"key": p.key, "type": p.kind, "label": p.label, "default": p.default}
                for p in self.properties
                if p.configurable
            ],
            "has_license": bool(self.license),
            "license": self.license[:4000],
            "has_checksums": bool(self.checksums),
        }

    # --- Reading the disks ------------------------------------------------------------

    def chunks(self, disk: DiskImage, progress: Callable[[int], None]) -> Iterator[bytes]:
        """The bytes of a disk image. Fails at the end if the checksum does not match."""
        algorithm, expected = self.checksums.get(disk.file, ("sha256", ""))
        digest = hashlib.new(algorithm)
        seen = 0

        class Watched:
            def __init__(self, inner: IO[bytes]) -> None:
                self.inner = inner

            def read(self, size: int = -1) -> bytes:
                nonlocal seen
                data = self.inner.read(size)
                digest.update(data)
                seen += len(data)
                progress(seen)
                return data

        first = True
        with _open(self.path, disk.file) as raw:
            watched = cast(IO[bytes], Watched(raw))
            source = gzip.GzipFile(fileobj=watched) if disk.gzipped else watched
            while data := source.read(CHUNK):
                if first:
                    first = False
                    if data[:4] != SPARSE_MAGIC:
                        raise EsxiError(f"{disk.file} is not a sparse VMDK, which OVF calls for")
                    # Some tools write version 1, which ESXi refuses although it can read it.
                    if b'createType="streamOptimized"' in data and data[4] < 3:
                        data = data[:4] + b"\x03" + data[5:]
                yield data
            while watched.read(CHUNK):  # anything after the end counts for the checksum
                pass
        if expected and digest.hexdigest() != expected:
            raise EsxiError(f"{disk.file} is damaged, its checksum does not match the manifest")


@contextmanager
def _open(package: Path, name: str) -> Iterator[IO[bytes]]:
    if package.suffix.lower() == ".ova":
        with tarfile.open(package, "r:") as archive:
            inner = archive.extractfile(name)
            if inner is None:
                raise EsxiError(f"{name} in {package.name} is not a file")
            with inner:
                yield inner
    else:
        with (package.parent / name).open("rb") as handle:
            yield handle


def _files(package: Path) -> dict[str, int]:
    if package.suffix.lower() == ".ova":
        with tarfile.open(package, "r:") as archive:
            return {m.name: m.size for m in archive if m.isreg()}
    return {p.name: p.stat().st_size for p in package.parent.iterdir() if p.is_file()}


# --- XML ------------------------------------------------------------------------------


def _local(name: str) -> str:
    return name.rpartition("}")[2]


def _attr(element: ET.Element, name: str) -> str:
    """An attribute without regard to its namespace, which differs between tools."""
    return next((v for k, v in element.attrib.items() if _local(k) == name), "")


def _all(element: ET.Element, name: str) -> Iterator[ET.Element]:
    return (e for e in element.iter() if _local(e.tag) == name)


def _child(element: ET.Element, name: str) -> str:
    for child in element:
        if _local(child.tag) == name:
            return (child.text or "").strip()
    return ""


def _unit(text: str) -> int:
    """'byte * 2^30' and 'MegaBytes' both occur."""
    clean = text.replace(" ", "").lower()
    if match := re.fullmatch(r"byte\*2\^(\d+)", clean):
        return int(2 ** int(match[1]))
    names = {"": 1, "byte": 1, "bytes": 1, "kilobytes": 2**10, "kb": 2**10,
             "megabytes": 2**20, "mb": 2**20, "gigabytes": 2**30, "gb": 2**30}  # fmt: skip
    if clean not in names:
        raise EsxiError(f"unknown unit '{text}' in the OVF file")
    return names[clean]


_SCSI = {"lsilogic": "lsilogic", "lsilogicsas": "lsisas1068", "virtualscsi": "pvscsi",
         "buslogic": "buslogic"}  # fmt: skip
_NIC = {"e1000": "e1000", "e1000e": "e1000e", "vmxnet3": "vmxnet3", "pcnet32": "vlance"}


def _guest(os_type: str) -> str:
    """'ubuntu64Guest' and 'windows2019srv_64Guest' become 'ubuntu-64' and so on."""
    text = os_type.replace("otherGuest64", "other64Guest").removesuffix("Guest")
    return re.sub(r"[_-]?64$", "-64", text).lower() or "other-64"


def _manifest(text: str) -> dict[str, tuple[str, str]]:
    found = {}
    for algorithm, name, digest in re.findall(
        r"^(SHA1|SHA256|SHA512)\s*\((.+?)\)\s*=\s*([0-9a-fA-F]+)\s*$", text, re.M
    ):
        found[name] = (algorithm.lower(), digest.lower())
    return found


def _hardware(package: Package, section: ET.Element, wanted: str) -> None:
    for system in _all(section, "VirtualSystemType"):
        versions = re.findall(r"vmx-(\d+)", system.text or "")
        package.hardware = max((int(v) for v in versions), default=0)
    for config in _all(section, "Config"):
        if _attr(config, "key") == "firmware":
            package.firmware = _attr(config, "value") or "bios"

    items = []
    for item in section.iter():
        if _local(item.tag) in ("Item", "StorageItem", "EthernetPortItem"):
            only_for = _attr(item, "configuration").split()
            if not only_for or wanted in only_for:
                items.append(item)

    buses: dict[str, tuple[str, int]] = {}
    counts: dict[str, int] = {}
    for item in items:
        kind, subtype = _child(item, "ResourceType"), _child(item, "ResourceSubType").lower()
        bus = ""
        if kind == "5":
            bus = "ide"
        elif kind == "6":
            bus = "scsi"
        elif kind == "20":
            bus = "nvme" if "nvme" in subtype else "sata"
        if bus:
            number = counts.get(bus, 0)
            counts[bus] = number + 1
            buses[_child(item, "InstanceID")] = (bus, number)
            package.controllers[bus, number] = _SCSI.get(subtype, "lsilogic")

    for item in items:
        kind = _child(item, "ResourceType")
        if kind == "3":
            package.cpus = int(_child(item, "VirtualQuantity") or 1)
        elif kind == "4":
            size = int(_child(item, "VirtualQuantity") or 0)
            package.memory_mb = size * _unit(_child(item, "AllocationUnits") or "MB") // 2**20
        elif kind == "10":
            model = _NIC.get(_child(item, "ResourceSubType").lower().split(" ")[0], "e1000")
            package.nics.append((_child(item, "Connection"), model))
        elif kind == "17":
            disk = _child(item, "HostResource").rpartition("/")[2]
            parent = buses.get(_child(item, "Parent"))
            if disk not in package.disks or parent is None:
                raise EsxiError("the OVF file attaches a disk that it does not describe")
            unit = int(_child(item, "AddressOnParent") or 0)
            package.slots.append(Slot(disk, *parent, unit))


def read(path: Path) -> Package:
    try:
        return _read(path)
    except (tarfile.TarError, ET.ParseError, ValueError, OSError, KeyError) as exc:
        raise EsxiError(f"cannot read {path.name}: {exc}") from exc


def _read(path: Path) -> Package:
    files = _files(path)
    if path.suffix.lower() == ".ova":
        described = [name for name in files if name.lower().endswith(".ovf")]
        if len(described) != 1:
            raise EsxiError(f"{path.name} does not contain exactly one OVF file")
        ovf = described[0]
    else:
        ovf = path.name
    if files[ovf] > 20 * 2**20:
        raise EsxiError("the OVF file is too large to be real")
    with _open(path, ovf) as handle:
        raw = handle.read()
    if b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:
        raise EsxiError("the OVF file declares XML entities, which is not allowed here")
    root = ET.fromstring(raw)

    package = Package(path)
    manifest = str(PurePosixPath(ovf).with_suffix(".mf"))
    if manifest in files:
        with _open(path, manifest) as handle:
            package.checksums = _manifest(handle.read().decode(errors="replace"))
        algorithm, expected = package.checksums.get(ovf, ("sha256", ""))
        if expected and hashlib.new(algorithm, raw).hexdigest() != expected:
            raise EsxiError(f"{ovf} is damaged, its checksum does not match the manifest")

    if any(_local(e.tag) == "VirtualSystemCollection" for e in root):
        raise EsxiError("packages that hold several VMs are not supported")
    system = next(_all(root, "VirtualSystem"), None)
    if system is None:
        raise EsxiError("the OVF file describes no VM")

    images = {}
    for file in _all(root, "File"):
        if _attr(file, "chunkSize"):
            raise EsxiError("packages with disks split into chunks are not supported")
        images[_attr(file, "id")] = (_attr(file, "href"), _attr(file, "compression") == "gzip")
    for disk in _all(root, "Disk"):
        href, gzipped = images.get(_attr(disk, "fileRef"), ("", False))
        if href and ("/" in href or "\\" in href or href not in files):
            raise EsxiError(f"the disk image '{href}' is missing from the package")
        capacity = int(_attr(disk, "capacity")) * _unit(_attr(disk, "capacityAllocationUnits"))
        package.disks[_attr(disk, "diskId")] = DiskImage(
            id=_attr(disk, "diskId"),
            capacity_gb=round(capacity / 2**30, 2),
            file=href,
            file_bytes=files.get(href, 0),
            populated_bytes=int(_attr(disk, "populatedSize") or 0),
            gzipped=gzipped,
        )

    package.name = _child(system, "Name") or _attr(system, "id") or path.stem
    chosen = ""
    for option in _all(root, "Configuration"):
        if not chosen or _attr(option, "default").lower() == "true":
            chosen = _attr(option, "id")
    for section in system:
        kind = _local(section.tag)
        if kind == "OperatingSystemSection":
            package.guest_os = _guest(_attr(section, "osType"))
        elif kind == "VirtualHardwareSection" and not package.slots:
            package.transports = _attr(section, "transport").split()
            _hardware(package, section, chosen)
        elif kind == "ProductSection":
            package.product = package.product or " ".join(
                filter(None, (_child(section, "Product"), _child(section, "Version")))
            )
            prefix, suffix = _attr(section, "class"), _attr(section, "instance")
            for prop in _all(section, "Property"):
                key = ".".join(filter(None, (prefix, _attr(prop, "key"), suffix)))
                package.properties.append(
                    Property(
                        key=key,
                        kind=_attr(prop, "type"),
                        label=_child(prop, "Label"),
                        default=_attr(prop, "value"),
                        configurable=_attr(prop, "userConfigurable").lower() == "true",
                    )
                )
    package.license = "\n".join(
        _child(section, "License") for section in _all(root, "EulaSection")
    ).strip()
    if not package.slots:
        raise EsxiError("the OVF file describes no disks")
    return package


def environment(values: dict[str, str]) -> str:
    """The document through which an appliance learns the values of its properties."""
    rows = "\n".join(
        f"    <Property oe:key={quoteattr(k)} oe:value={quoteattr(v)}/>" for k, v in values.items()
    )
    space = "http://schemas.dmtf.org/ovf/environment/1"
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<Environment xmlns="{space}" xmlns:oe="{space}" oe:id="">\n'
        f"  <PropertySection>\n{rows}\n  </PropertySection>\n</Environment>\n"
    )
