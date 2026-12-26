"""Deploying VMs: new ones, clones, OVA and OVF packages, and uploads."""

from __future__ import annotations

import base64
import json
import re
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from esxifreemcp import ovf
from esxifreemcp.errors import EsxiError
from esxifreemcp.host.base import LONG, usable_name
from esxifreemcp.host.disks import FORMATS, Disks
from esxifreemcp.jobs import Job
from esxifreemcp.parsing import Vmx, disk_gigabytes
from esxifreemcp.ssh import quote

HARDWARE = {"6.5": 13, "6.7": 14, "7.0": 17, "8.0": 20, "9.0": 22}


def _percent(job: Job, what: str, total: int) -> Callable[[int], None]:
    def progress(done: int) -> None:
        job.step = f"{what}, {100 * done // max(total, 1)} %"

    return progress


def _file_chunks(source: Path, size: int, job: Job) -> Iterator[bytes]:
    progress, done = _percent(job, "sending the file", size), 0
    with source.open("rb") as handle:
        while data := handle.read(ovf.CHUNK):
            yield data
            done += len(data)
            progress(done)


class Deploy(Disks):
    def _hardware_version(self) -> int:
        text = self.ssh.run(quote("vmware", "-v"))
        match = re.search(r"ESXi (\d+\.\d+)", text)
        return HARDWARE.get(match[1] if match else "", 14)

    def _new_folder(self, name: str, datastore: str, need_gb: float) -> str:
        if any(vm.name == name for vm in self.vms()):
            raise EsxiError(f"a VM called '{name}' already exists")
        folder = f"{self._datastore(datastore)}/{name}"
        free = next(d["free_gb"] for d in self.datastores() if d["name"] == datastore)
        if free < need_gb:
            raise EsxiError(f"{datastore} has {free} GB free, this needs up to {need_gb:g} GB")
        try:
            # Without -p, mkdir fails if the folder exists. So it is ours if this works.
            self.ssh.run(quote("mkdir", folder))
        except EsxiError as exc:
            raise EsxiError(f"cannot create the folder [{datastore}] {name}: {exc}") from exc
        return folder

    def _undo(self, folder: str, disks: list[str], files: list[str]) -> None:
        """Remove what a failed attempt left, by exact name and never recursively."""
        steps = [quote("vmkfstools", "-U", f"{folder}/{disk}") for disk in disks]
        steps += [quote("rm", "-f", f"{folder}/{file}") for file in files]
        steps.append(quote("rmdir", folder))
        self.ssh.run("; ".join(f"{step} 2>/dev/null" for step in steps), check=False, timeout=300)

    @staticmethod
    def _skeleton(
        name: str, guest_os: str, firmware: str, hardware: int, cpus: int, memory_mb: int
    ) -> Vmx:
        vmx = Vmx({
            ".encoding": "UTF-8", "config.version": "8", "virtualHW.version": hardware,
            "displayName": name, "guestOS": guest_os, "firmware": firmware,
            "numvcpus": cpus, "cpuid.coresPerSocket": cpus, "memSize": memory_mb,
            "nvram": f"{name}.nvram", "powerType.powerOff": "default",
            "powerType.reset": "default", "powerType.suspend": "default",
            "tools.syncTime": "FALSE", "floppy0.present": "FALSE", "svga.present": "TRUE",
            "hpet0.present": "TRUE", "vmci0.present": "TRUE",
            "pciBridge0.present": "TRUE",
        })  # fmt: skip
        for bridge in range(4, 8):
            vmx[f"pciBridge{bridge}.present"] = "TRUE"
            vmx[f"pciBridge{bridge}.virtualDev"] = "pcieRootPort"
            vmx[f"pciBridge{bridge}.functions"] = "8"
        return vmx

    @staticmethod
    def _cd_drive(vmx: Vmx, bus: str, image: str = "") -> None:
        vmx[f"{bus}.present"] = "TRUE"
        vmx[f"{bus}:0.present"] = "TRUE"
        vmx[f"{bus}:0.deviceType"] = "cdrom-image" if image else "atapi-cdrom"
        vmx[f"{bus}:0.fileName"] = image or "emptyBackingString"
        vmx[f"{bus}:0.startConnected"] = "TRUE" if image else "FALSE"
        if not image:
            vmx[f"{bus}:0.clientDevice"] = "TRUE"

    def create_vm(
        self,
        name: str,
        datastore: str,
        network: str,
        cpus: int,
        memory_mb: int,
        disk_gb: int,
        guest_os: str,
        iso: str | None,
        firmware: str,
        disk_format: str,
        power_on: bool,
    ) -> dict[str, Any]:
        self.need("full")
        usable_name(name, "the VM name")
        self._limits(cpus, memory_mb)
        if not re.fullmatch(r"[A-Za-z0-9-]{2,40}", guest_os):
            raise EsxiError("guest_os must be an ESXi id such as ubuntu-64 or windows2019srv-64")
        if not 1 <= disk_gb <= 62_000:
            raise EsxiError("disk_gb must be between 1 and 62000")
        self._network(network)
        image = self._iso(iso) if iso else ""
        hardware = self._hardware_version()
        windows = guest_os.lower().startswith("win")

        vmx = self._skeleton(name, guest_os, firmware, hardware, cpus, memory_mb)
        # Windows has no drivers for the faster devices until VMware Tools is installed.
        vmx["scsi0.present"] = "TRUE"
        vmx["scsi0.virtualDev"] = "lsisas1068" if windows else "pvscsi"
        vmx["scsi0:0.present"] = "TRUE"
        vmx["scsi0:0.deviceType"] = "scsi-hardDisk"
        vmx["scsi0:0.fileName"] = f"{name}.vmdk"
        self._cd_drive(vmx, "sata0", image)
        vmx["ethernet0.present"] = "TRUE"
        vmx["ethernet0.virtualDev"] = "e1000e" if windows else "vmxnet3"
        vmx["ethernet0.networkName"] = network
        vmx["ethernet0.addressType"] = "generated"
        vmx["ethernet0.startConnected"] = "TRUE"

        with self.changing(f"create_vm {name}", (f"name:{name}",)):
            folder = self._new_folder(name, datastore, 1 if disk_format == "thin" else disk_gb)
            try:
                self.ssh.run(
                    quote(
                        "vmkfstools",
                        "-c",
                        f"{disk_gb}G",
                        "-d",
                        FORMATS[disk_format],
                        f"{folder}/{name}.vmdk",
                    ),
                    timeout=LONG if disk_format == "eager" else 900,
                )
                self._write(f"{folder}/{name}.vmx", vmx.render())
                vm_id = self._register(f"{folder}/{name}.vmx", name)
            except EsxiError:
                self._undo(folder, [f"{name}.vmdk"], [f"{name}.vmx"])
                raise
        self._audit("create_vm", vm=name, datastore=datastore)
        out: dict[str, Any] = {"vm": name, "id": vm_id, "folder": f"[{datastore}] {name}"}
        if power_on:
            out.update(self.power(name, "on"))
        return out

    def prepare_clone(
        self,
        source: str,
        name: str,
        datastore: str | None,
        network: str | None,
        cpus: int | None,
        memory_mb: int | None,
        hostname: str | None,
        user_data: str | None,
        network_config: dict[str, Any] | None,
        disk_format: str,
        power_on: bool,
    ) -> tuple[str, Callable[[Job], Any]]:
        self.need("full")
        usable_name(name, "the VM name")
        origin = self._off(self.find(source))
        if self._snapshots(origin):
            raise EsxiError(f"{origin.name} has snapshots. Delete them, or clone a VM without any")
        vmx = Vmx.parse(self._read(origin.path))
        if "encryption.keySafe" in vmx or vmx.is_true("vtpm.present"):
            raise EsxiError("encrypted VMs and VMs with a virtual TPM cannot be copied this way")
        self._limits(
            cpus or int(vmx.get("numvcpus", "1")), memory_mb or int(vmx.get("memSize", "4"))
        )
        if network:
            self._network(network)
        disks = vmx.disks()
        size = 0.0
        for file in disks.values():
            if "/" in file:
                raise EsxiError(f"disk {file} is outside the VM's own folder, so it is not copied")
            descriptor = self._read(f"{origin.folder}/{file}")
            if 'createType="vmfsPassthrough' in descriptor or 'createType="vmfsRaw' in descriptor:
                raise EsxiError(f"disk {file} is a raw device mapping, which cannot be copied")
            size += disk_gigabytes(descriptor)
        target = datastore or origin.datastore

        def work(job: Job) -> dict[str, Any]:
            job.step = "waiting for other work on these VMs"
            hold = self.changing(
                f"clone_vm {name}", (f"name:{name}",), ("host", f"vm:{origin.id}"), wait=LONG
            )
            with hold:
                self._off(self.again(origin))
                job.step = "creating the folder"
                folder = self._new_folder(name, target, 1 if disk_format == "thin" else size)
                made: list[str] = []
                files = [f"{name}.vmx", f"{name}.nvram"]
                try:
                    for index, (device, file) in enumerate(disks.items()):
                        copy = f"{name}.vmdk" if index == 0 else f"{name}_{index}.vmdk"
                        job.step = f"copying disk {index + 1} of {len(disks)}"
                        made.append(copy)
                        self.ssh.run(
                            quote("vmkfstools", "-i", f"{origin.folder}/{file}", "-d",
                                  FORMATS[disk_format], f"{folder}/{copy}"),
                            timeout=LONG,
                        )  # fmt: skip
                        vmx[f"{device}.fileName"] = copy
                    nvram = vmx.get("nvram")
                    if nvram and "/" not in nvram and self._exists(f"{origin.folder}/{nvram}"):
                        self.ssh.run(
                            quote("cp", f"{origin.folder}/{nvram}", f"{folder}/{name}.nvram")
                        )
                    job.step = "writing the settings"
                    self._personalise(vmx, name, network, cpus, memory_mb)
                    self._cloud_init(vmx, name, hostname, user_data, network_config)
                    self._write(f"{folder}/{name}.vmx", vmx.render())
                    vm_id = self._register(f"{folder}/{name}.vmx", name)
                except EsxiError:
                    self._undo(folder, made, files)
                    raise
            self._audit("clone_vm", vm=name, source=origin.name, datastore=target)
            out: dict[str, Any] = {"vm": name, "id": vm_id, "folder": f"[{target}] {name}"}
            if power_on:
                job.step = "starting the VM"
                out.update(self.power(name, "on"))
            return out

        return f"Clone {origin.name} to {name} ({size:g} GB of disks)", work

    @staticmethod
    def _personalise(
        vmx: Vmx, name: str, network: str | None, cpus: int | None, memory_mb: int | None
    ) -> None:
        """Remove everything that identifies the original, so that ESXi makes new values."""
        vmx.drop(r"uuid\..*|vc\.uuid|vm\.genidx?|ethernet\d+\.(generatedaddress.*|address)")
        vmx.drop(r"sched\.swap\.derivedname|migrate\.hostlog.*|vmxstats\.filename|guestinfo\..*")
        for number in range(10):
            if vmx.is_true(f"ethernet{number}.present"):
                vmx[f"ethernet{number}.addressType"] = "generated"
        vmx["displayName"] = name
        vmx["nvram"] = f"{name}.nvram"
        if network:
            vmx["ethernet0.networkName"] = network
        if cpus:
            vmx["numvcpus"] = cpus
            vmx["cpuid.coresPerSocket"] = cpus
        if memory_mb:
            vmx["memSize"] = memory_mb

    @staticmethod
    def _cloud_init(
        vmx: Vmx,
        name: str,
        hostname: str | None,
        user_data: str | None,
        network_config: dict[str, Any] | None,
    ) -> None:
        """Hand settings to cloud-init, whose VMware data source reads guestinfo."""
        if not (hostname or user_data or network_config):
            return
        meta: dict[str, Any] = {"instance-id": f"{name}-{int(time.time())}"}
        if hostname:
            meta["local-hostname"] = hostname
        if network_config:
            meta["network"] = network_config

        def pack(key: str, text: str) -> None:
            vmx[f"guestinfo.{key}"] = base64.b64encode(text.encode()).decode()
            vmx[f"guestinfo.{key}.encoding"] = "base64"

        pack("metadata", json.dumps(meta))  # JSON is valid YAML
        pack("userdata", user_data or "#cloud-config\n{}\n")

    def prepare_upload(
        self, source: Path, datastore: str, folder: str
    ) -> tuple[str, Callable[[Job], Any]]:
        self.need("full")
        base = self._datastore(datastore)
        usable_name(folder, "the folder name")
        usable_name(source.name, "the file name")
        target = f"{base}/{folder}/{source.name}"
        size = source.stat().st_size
        if self._exists(target):
            raise EsxiError(f"[{datastore}] {folder}/{source.name} already exists")
        free = next(d["free_gb"] for d in self.datastores() if d["name"] == datastore)
        if free < size / 2**30:
            raise EsxiError(f"{datastore} has only {free} GB free")

        def work(job: Job) -> dict[str, Any]:
            job.step = "sending the file"
            part = f"{target}.part"
            self.ssh.run(quote("mkdir", "-p", f"{base}/{folder}"))
            with self.changing(f"upload {source.name}", (f"file:{target}",)):
                try:
                    self.ssh.send(quote(part), _file_chunks(source, size, job), LONG)
                    arrived = int(self.ssh.run(f"wc -c < {quote(part)}").strip())
                    if arrived != size:
                        raise EsxiError(f"only {arrived} of {size} bytes arrived")
                    self.ssh.run(quote("mv", part, target))
                except EsxiError:
                    self.ssh.run(quote("rm", "-f", part), check=False)
                    raise
            self._audit("upload_iso", file=source.name, datastore=datastore)
            return {"iso": f"[{datastore}] {folder}/{source.name}"}

        return f"Upload {source.name} ({size / 2**30:.1f} GB)", work

    def prepare_ovf(
        self,
        source: Path,
        name: str | None,
        datastore: str,
        networks: dict[str, str] | str,
        properties: dict[str, str] | None,
        cpus: int | None,
        memory_mb: int | None,
        disk_format: str,
        accept_license: bool,
        power_on: bool,
    ) -> tuple[str, Callable[[Job], Any]]:
        self.need("full")
        package = ovf.read(source)
        name = usable_name(name or re.sub(r"[^A-Za-z0-9._-]+", "-", package.name), "the VM name")
        if package.license and not accept_license:
            raise EsxiError(
                "this package has a license. Show it to the user (inspect_ovf returns it) and "
                "pass accept_license=true once they agree"
            )
        cpus, memory_mb = cpus or package.cpus, memory_mb or package.memory_mb
        self._limits(cpus, memory_mb)

        mapping = networks if isinstance(networks, dict) else {}
        if isinstance(networks, str):
            mapping = {network: networks for network in package.networks}
        if missing := [n for n in package.networks if n not in mapping]:
            raise EsxiError(f"say which port group to use for: {', '.join(missing)}")
        for group in set(mapping.values()):
            self._network(group)

        known = {p.key: p for p in package.properties}
        if unknown := [key for key in properties or {} if key not in known]:
            raise EsxiError(f"unknown properties: {', '.join(unknown)}. See inspect_ovf")
        values = {key: p.default for key, p in known.items()} | (properties or {})

        hardware = self._hardware_version()
        if package.hardware > hardware:
            raise EsxiError(
                f"this package needs virtual hardware {package.hardware}, "
                f"the host offers up to {hardware}"
            )
        hardware = package.hardware or hardware
        images = [package.disks[slot.disk] for slot in package.slots]
        packed = sum(image.file_bytes for image in images) / 2**30
        space = sum(
            image.capacity_gb
            if disk_format != "thin"
            else max(image.populated_bytes, image.file_bytes) / 2**30
            for image in images
        )

        def settings() -> tuple[Vmx, list[str]]:
            vmx = self._skeleton(
                name, package.guest_os, package.firmware, hardware, cpus, memory_mb
            )
            for (bus, number), model in package.controllers.items():
                if bus != "ide":
                    vmx[f"{bus}{number}.present"] = "TRUE"
                if bus == "scsi":
                    vmx[f"scsi{number}.virtualDev"] = model
            files = []
            for index, slot in enumerate(package.slots):
                device = f"{slot.bus}{slot.controller}:{slot.unit}"
                files.append(f"{name}.vmdk" if index == 0 else f"{name}_{index}.vmdk")
                vmx[f"{device}.present"] = "TRUE"
                vmx[f"{device}.deviceType"] = {"scsi": "scsi-hardDisk", "ide": "ata-hardDisk"}.get(
                    slot.bus, "disk"
                )
                vmx[f"{device}.fileName"] = files[-1]
            for index, (network, model) in enumerate(package.nics):
                card = f"ethernet{index}"
                vmx[f"{card}.present"] = "TRUE"
                vmx[f"{card}.virtualDev"] = model
                vmx[f"{card}.networkName"] = mapping[network]
                vmx[f"{card}.addressType"] = "generated"
                vmx[f"{card}.startConnected"] = "TRUE"
            if hardware >= 10:
                used = {number for bus, number in package.controllers if bus == "sata"}
                self._cd_drive(vmx, f"sata{min(set(range(5)) - used, default=4)}")
            if values:
                vmx["guestinfo.ovfEnv"] = ovf.environment(values)
            return vmx, files

        def work(job: Job) -> dict[str, Any]:
            vmx, files = settings()
            made: list[str] = []
            with self.changing(f"deploy_ovf {name}", (f"name:{name}",)):
                folder = self._new_folder(name, datastore, round(packed + space, 1))
                part = "import.vmdk"
                try:
                    for index, (image, file) in enumerate(zip(images, files, strict=True)):
                        where = f"disk {index + 1} of {len(files)}"
                        made.append(file)
                        if not image.file:
                            size = f"{round(image.capacity_gb * 1024)}M"
                            self.ssh.run(
                                quote("vmkfstools", "-c", size, "-d", FORMATS[disk_format],
                                      f"{folder}/{file}"),
                                timeout=LONG,
                            )  # fmt: skip
                            continue
                        progress = _percent(job, f"sending {where}", image.file_bytes)
                        self.ssh.send(
                            quote(f"{folder}/{part}"), package.chunks(image, progress), LONG
                        )
                        job.step = f"converting {where}"
                        self.ssh.run(
                            quote("vmkfstools", "-i", f"{folder}/{part}", "-d",
                                  FORMATS[disk_format], f"{folder}/{file}"),
                            timeout=LONG,
                        )  # fmt: skip
                        self.ssh.run(quote("rm", "-f", f"{folder}/{part}"))
                    job.step = "writing the settings"
                    self._write(f"{folder}/{name}.vmx", vmx.render())
                    vm_id = self._register(f"{folder}/{name}.vmx", name)
                except EsxiError:
                    self._undo(folder, made, [part, f"{name}.vmx"])
                    raise
            self._audit("deploy_ovf", vm=name, source=source.name, datastore=datastore)
            out: dict[str, Any] = {"vm": name, "id": vm_id, "folder": f"[{datastore}] {name}"}
            if values and "com.vmware.guestInfo" not in package.transports:
                out["note"] = (
                    "this appliance reads its properties from a CD, which is not supported. "
                    "Configure it on its console instead"
                )
            if power_on:
                job.step = "starting the VM"
                out.update(self.power(name, "on"))
            return out

        return f"Deploy {source.name} as {name} ({packed:.1f} GB to send)", work
