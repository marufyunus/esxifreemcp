from __future__ import annotations

import hashlib
import io
import json
import struct
import sys
import tarfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp import Client

import fake_esxi
from esxifreemcp.config import Config, parse
from esxifreemcp.server import build


class Lab:
    """A simulated host, with an MCP client in front of it."""

    def __init__(self, tmp: Path) -> None:
        self.root = tmp / "host"
        self.files = tmp / "files"
        self.audit = tmp / "audit.jsonl"
        self.files.mkdir()
        fake_esxi.create(self.root)
        self.config = self.configure()
        self.server = build(self.config)

    def configure(self, server: dict[str, Any] | None = None, **host: Any) -> Config:
        self.config = parse({
            "hosts": {"lab": {"address": "192.0.2.10", "share_connection": False, **host}},
            "server": {
                "ssh_command": [sys.executable, fake_esxi.__file__, str(self.root)],
                "file_dirs": [str(self.files)],
                "audit_log": str(self.audit),
                **(server or {}),
            },
        })  # fmt: skip
        self.server = build(self.config)
        return self.config

    def raw(self, name: str, /, **arguments: Any) -> Any:
        async def go() -> Any:
            async with Client(self.server) as client:
                return await client.call_tool(name, arguments)

        return anyio.run(go)

    def tools(self) -> list[str]:
        async def go() -> list[str]:
            async with Client(self.server) as client:
                return [tool.name for tool in (await client.list_tools()).tools]

        return anyio.run(go)

    def __call__(self, name: str, /, **arguments: Any) -> Any:
        result = self.raw(name, **arguments)
        text = "".join(c.text for c in result.content)
        assert not result.is_error, text
        content = result.structured_content
        return content["result"] if set(content) == {"result"} else content

    def refused(self, name: str, /, **arguments: Any) -> str:
        result = self.raw(name, **arguments)
        assert result.is_error, result
        return "".join(c.text for c in result.content)

    @property
    def state(self) -> dict[str, Any]:
        return json.loads((self.root / "state.json").read_text())

    def set(self, **values: Any) -> None:
        (self.root / "state.json").write_text(json.dumps({**self.state, **values}))

    def store(self, path: str = "") -> Path:
        return self.root / "vmfs/volumes/datastore1" / path

    def vm(self, name: str = "web", **extra: Any) -> dict[str, Any]:
        return self("create_vm", name=name, datastore="datastore1", network="VM Network", **extra)


@pytest.fixture
def lab(tmp_path: Path) -> Lab:
    return Lab(tmp_path)


OVF = """<?xml version="1.0"?>
<Envelope xmlns="http://schemas.dmtf.org/ovf/envelope/1"
 xmlns:ovf="http://schemas.dmtf.org/ovf/envelope/1" xmlns:vmw="http://www.vmware.com/schema/ovf"
 xmlns:r="http://schemas.dmtf.org/wbem/wscim/1/cim-schema/2/CIM_ResourceAllocationSettingData"
 xmlns:v="http://schemas.dmtf.org/wbem/wscim/1/cim-schema/2/CIM_VirtualSystemSettingData">
 <References><File ovf:id="f1" ovf:href="disk1.vmdk"/></References>
 <DiskSection><Info/>
  <Disk ovf:diskId="d1" ovf:fileRef="f1" ovf:capacity="4" ovf:capacityAllocationUnits="byte * 2^30"/>
  <Disk ovf:diskId="d2" ovf:capacity="1024" ovf:capacityAllocationUnits="MegaBytes"/>
 </DiskSection>
 <VirtualSystem ovf:id="appliance"><Info/><Name>My Appliance</Name>
  <OperatingSystemSection ovf:id="101" vmw:osType="other3xLinux64Guest"><Info/></OperatingSystemSection>
  {license}
  <VirtualHardwareSection ovf:transport="com.vmware.guestInfo"><Info/>
   <System><v:VirtualSystemType>vmx-13</v:VirtualSystemType></System>
   <Item><r:InstanceID>1</r:InstanceID><r:ResourceType>3</r:ResourceType><r:VirtualQuantity>2</r:VirtualQuantity></Item>
   <Item><r:AllocationUnits>byte * 2^20</r:AllocationUnits><r:InstanceID>2</r:InstanceID><r:ResourceType>4</r:ResourceType><r:VirtualQuantity>4096</r:VirtualQuantity></Item>
   <Item><r:InstanceID>3</r:InstanceID><r:ResourceSubType>VirtualSCSI</r:ResourceSubType><r:ResourceType>6</r:ResourceType></Item>
   <Item><r:AddressOnParent>0</r:AddressOnParent><r:HostResource>ovf:/disk/d1</r:HostResource><r:InstanceID>4</r:InstanceID><r:Parent>3</r:Parent><r:ResourceType>17</r:ResourceType></Item>
   <Item><r:AddressOnParent>1</r:AddressOnParent><r:HostResource>ovf:/disk/d2</r:HostResource><r:InstanceID>5</r:InstanceID><r:Parent>3</r:Parent><r:ResourceType>17</r:ResourceType></Item>
   <Item><r:Connection>LAN</r:Connection><r:InstanceID>6</r:InstanceID><r:ResourceSubType>VmxNet3</r:ResourceSubType><r:ResourceType>10</r:ResourceType></Item>
   <vmw:Config ovf:required="false" vmw:key="firmware" vmw:value="efi"/>
  </VirtualHardwareSection>
  <ProductSection><Info/><Product>Appliance</Product><Version>2.1</Version>
   <Property ovf:key="hostname" ovf:type="string" ovf:userConfigurable="true" ovf:value="app"><Label>Host name</Label></Property>
   <Property ovf:key="build" ovf:type="string" ovf:value="77"/>
  </ProductSection>
 </VirtualSystem>
</Envelope>"""  # noqa: E501


def sparse_disk(gigabytes: int = 4, version: int = 1) -> bytes:
    header = b"KDMV" + struct.pack("<IIQ", version, 3, gigabytes * 2**21)
    text = b'# Disk DescriptorFile\ncreateType="streamOptimized"\n'
    return header.ljust(512, b"\0") + text.ljust(512, b"\0") + bytes(range(256)) * 9000


@pytest.fixture
def make_ova(lab: Lab) -> Callable[..., Path]:
    def make(
        name: str = "app.ova", license: str = "", damage: bool = False, ovf: str = OVF
    ) -> Path:
        text = ovf.replace("{license}", license).encode()
        disk = sparse_disk()
        manifest = "".join(
            f"SHA256({file})= {hashlib.sha256(data).hexdigest()}\n"
            for file, data in (("app.ovf", text), ("disk1.vmdk", disk))
        ).encode()
        if damage:
            disk = disk[:-1] + b"X"
        path = lab.files / name
        with tarfile.open(path, "w") as archive:
            for file, data in (("app.ovf", text), ("app.mf", manifest), ("disk1.vmdk", disk)):
                info = tarfile.TarInfo(file)
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
        return path

    return make
