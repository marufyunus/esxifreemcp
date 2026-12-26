"""Virtual machines: looking at them, power, snapshots, settings and inventory."""

from __future__ import annotations

import posixpath
import re
import time
from collections.abc import Callable
from typing import Any

from esxifreemcp.errors import EsxiError, HostTimeout
from esxifreemcp.host.base import LONG, Base, changes_vm, usable_name
from esxifreemcp.jobs import Job
from esxifreemcp.parsing import (
    Snapshot,
    VmEntry,
    Vmx,
    disk_gigabytes,
    flatten,
    parse_object,
    parse_power,
    parse_snapshots,
)
from esxifreemcp.ssh import quote

RESERVED = re.compile(
    r"file|path|dir|nvram|log|encryption|extended|uuid|address|^displayname$|^config\.|"
    r"^virtualhw\.|\.present$|\.devicetype$|^numvcpus$|^memsize$|^cpuid\.corespersocket$|^\.",
    re.I,
)


class Vms(Base):
    def list_vms(self) -> list[dict[str, Any]]:
        found = self.vms()
        if not found:
            return []
        script = "; ".join(
            f"echo @@{vm.id}; {quote('vim-cmd', 'vmsvc/power.getstate', vm.id)}" for vm in found
        )
        states = {}
        for block in self.ssh.run(script, timeout=180, check=False).split("@@")[1:]:
            number, _, text = block.partition("\n")
            states[int(number)] = parse_power(text)
        return [
            {
                "id": vm.id,
                "name": vm.name,
                "power": states.get(vm.id, "unknown"),
                "guest_os": vm.guest_os,
                "file": f"[{vm.datastore}] {vm.file}",
                "protected": vm.name in self.config.protected_vms,
            }
            for vm in found
        ]

    def vm_info(self, wanted: str) -> dict[str, Any]:
        vm = self.find(wanted)
        summary = parse_object(self._vim("vmsvc/get.summary", vm.id))
        guest = parse_object(self._vim("vmsvc/get.guest", vm.id)) or {}
        runtime, config = summary.get("runtime") or {}, summary.get("config") or {}
        stats = summary.get("quickStats") or {}
        vmx = Vmx.parse(self._read(vm.path))
        disks = []
        for device, file in vmx.disks().items():
            entry: dict[str, Any] = {"device": device, "file": file}
            try:
                entry["size_gb"] = disk_gigabytes(self._read(posixpath.join(vm.folder, file)))
            except (EsxiError, ValueError):
                entry["size_gb"] = None
            disks.append(entry)
        nics = [
            {
                "network": nic.get("network"),
                "mac": nic.get("macAddress"),
                "ip": nic.get("ipAddress") or [],
                "connected": nic.get("connected"),
            }
            for nic in guest.get("net") or []
        ]
        cdrom = vmx.cdrom()
        out = {
            "id": vm.id,
            "name": vm.name,
            "power": self.state(vm),
            "guest_os": vm.guest_os,
            "hardware_version": vm.hardware,
            "cpus": config.get("numCpu"),
            "memory_mb": config.get("memorySizeMB"),
            "ip_address": guest.get("ipAddress"),
            "guest_hostname": guest.get("hostName"),
            "tools": guest.get("toolsRunningStatus"),
            "networks": nics,
            "disks": disks,
            "iso": vmx.get(f"{cdrom}.fileName") if cdrom else None,
            "cpu_usage_mhz": stats.get("overallCpuUsage"),
            "memory_usage_mb": stats.get("guestMemoryUsage"),
            "uptime_seconds": stats.get("uptimeSeconds"),
            "started": runtime.get("bootTime"),
            "folder": f"[{vm.datastore}] {posixpath.dirname(vm.file)}",
            "protected": vm.name in self.config.protected_vms,
        }
        if question := self._question(vm):
            out["waiting_for_answer"] = question
        return out

    @changes_vm("operate")
    def power(self, vm: VmEntry, action: str, wait: float = 60) -> dict[str, Any]:
        verbs = {
            "on": ("vmsvc/power.on", "on"),
            "shutdown": ("vmsvc/power.shutdown", "off"),
            "restart": ("vmsvc/power.reboot", "on"),
            "suspend": ("vmsvc/power.suspend", "suspended"),
            "force_off": ("vmsvc/power.off", "off"),
            "force_reset": ("vmsvc/power.reset", "on"),
        }
        verb, goal = verbs[action]
        before = self.state(vm)
        if before == goal and action not in ("restart", "force_reset"):
            return {"vm": vm.name, "power": before, "note": "nothing to do"}
        if (
            action not in ("on",)
            and before != "on"
            and not (action == "force_off" and before == "suspended")
        ):
            raise EsxiError(f"{vm.name} is {before}, so '{action}' does not apply")
        self._audit("power", vm=vm.name, action=action)
        said = ""
        try:
            said = self._vim(verb, vm.id, timeout=max(wait, 30))
        except HostTimeout:
            pass  # a power-on blocks while ESXi waits for an answer, see below
        except EsxiError as exc:
            hint = ""
            if action in ("shutdown", "restart"):
                hint = ". This needs VMware Tools in the guest, 'force_off' works without"
            raise EsxiError(f"{exc}{hint}") from exc
        end = time.monotonic() + wait
        state = self.state(vm)
        while state != goal and time.monotonic() < end and "failed" not in said:
            if action == "on" and self._question(vm):
                break
            time.sleep(2)
            state = self.state(vm)
        out: dict[str, Any] = {"vm": vm.name, "power": state}
        if state != goal:
            if question := self._question(vm):
                out["waiting_for_answer"] = question
                out["note"] = "ESXi asks a question before it goes on, use answer_question"
            else:
                out["note"] = f"still not {goal} after {wait:g} seconds, check again later"
                if "failed" in said:
                    out["note"] = f"ESXi says: {said.strip()}. See host_log for the reason"
        return out

    @changes_vm("operate")
    def answer(self, vm: VmEntry, message_id: str, choice: int) -> dict[str, Any]:
        if not self._question(vm):
            raise EsxiError(f"{vm.name} is not waiting for an answer")
        if not re.fullmatch(r"[\w.-]+", message_id):
            raise EsxiError("the message id is the number shown in the question")
        self._audit("answer_question", vm=vm.name, choice=choice)
        self._vim("vmsvc/message", vm.id, message_id, choice)
        return {"vm": vm.name, "power": self.state(vm)}

    def _snapshots(self, vm: VmEntry) -> list[Snapshot]:
        return flatten(parse_snapshots(self._vim("vmsvc/snapshot.get", vm.id)))

    def _snapshot(self, vm: VmEntry, snapshot_id: int) -> Snapshot:
        for snapshot in self._snapshots(vm):
            if snapshot.id == snapshot_id:
                return snapshot
        raise EsxiError(f"{vm.name} has no snapshot with id {snapshot_id}")

    def snapshots(self, wanted: str) -> list[dict[str, Any]]:
        def show(snapshot: Snapshot) -> dict[str, Any]:
            return {
                "id": snapshot.id,
                "name": snapshot.name,
                "created": snapshot.created,
                "state": snapshot.state,
                "children": [show(child) for child in snapshot.children],
            }

        tree = parse_snapshots(self._vim("vmsvc/snapshot.get", self.find(wanted).id))
        return [show(snapshot) for snapshot in tree]

    @changes_vm("operate")
    def create_snapshot(
        self, vm: VmEntry, name: str, memory: bool, quiesce: bool
    ) -> dict[str, Any]:
        usable_name(name, "the snapshot name")
        if memory and quiesce:
            raise EsxiError("choose either memory or quiesce, not both")
        before = {s.id for s in self._snapshots(vm)}
        self._audit("create_snapshot", vm=vm.name, snapshot=name)
        self._vim(
            "vmsvc/snapshot.create", vm.id, name, name, int(memory), int(quiesce), timeout=900
        )
        for _ in range(30):
            new = [s for s in self._snapshots(vm) if s.id not in before]
            if new:
                return {"vm": vm.name, "snapshot_id": new[0].id, "name": new[0].name}
            time.sleep(1)
        raise EsxiError("ESXi accepted the request, but no new snapshot appeared")

    @changes_vm("full")
    def revert_snapshot(self, vm: VmEntry, snapshot_id: int, confirm: str) -> dict[str, Any]:
        snapshot = self._snapshot(vm, snapshot_id)
        self._confirmed(
            confirm,
            vm.name,
            f"Everything on {vm.name} since snapshot '{snapshot.name}' will be lost",
        )
        self._audit("revert_snapshot", vm=vm.name, snapshot=snapshot.name)
        self._vim("vmsvc/snapshot.revert", vm.id, snapshot_id, 0, timeout=900)
        return {"vm": vm.name, "reverted_to": snapshot.name, "power": self.state(vm)}

    def prepare_delete_snapshot(
        self, wanted: str, snapshot_id: int, confirm: str
    ) -> tuple[str, Callable[[Job], Any]]:
        self.need("full")
        vm = self.unprotected(self.find(wanted))
        snapshot = self._snapshot(vm, snapshot_id)
        self._confirmed(
            confirm, vm.name, f"Snapshot '{snapshot.name}' of {vm.name} can then no longer be used"
        )

        def work(job: Job) -> dict[str, Any]:
            job.step = "waiting for other work on this VM"
            with self.changing(f"delete_snapshot on {vm.name}", (f"vm:{vm.id}",), wait=LONG):
                job.step = "merging the snapshot into the disk"
                self._snapshot(self.again(vm), snapshot_id)
                self._audit("delete_snapshot", vm=vm.name, snapshot=snapshot.name)
                self._vim("vmsvc/snapshot.remove", vm.id, snapshot_id, 0, timeout=LONG)
                end = time.monotonic() + LONG
                while any(s.id == snapshot_id for s in self._snapshots(vm)):
                    if time.monotonic() > end:
                        raise EsxiError("the snapshot is still there")
                    time.sleep(3)
            return {"vm": vm.name, "deleted": snapshot.name}

        return f"Delete snapshot '{snapshot.name}' of {vm.name}", work

    def _edit(self, vm: VmEntry, change: Callable[[Vmx], None]) -> None:
        """Change the .vmx of a VM that is off. The previous file is kept beside it."""
        vmx = Vmx.parse(self._read(vm.path))
        if "displayName" not in vmx:
            raise EsxiError("the VM's settings file could not be read, so it was not changed")
        change(vmx)
        self.ssh.run(quote("cp", "-p", vm.path, f"{vm.path}.bak"))
        self._write(vm.path, vmx.render())
        self._vim("vmsvc/reload", vm.id)

    @changes_vm("full")
    def reconfigure(
        self,
        vm: VmEntry,
        cpus: int | None,
        memory_mb: int | None,
        name: str | None,
        options: dict[str, str] | None,
    ) -> dict[str, Any]:
        wanted = {"cpus": cpus, "memory_mb": memory_mb, "name": name, "options": options}
        changed = {key: value for key, value in wanted.items() if value}
        if not changed:
            raise EsxiError("nothing to change, give cpus, memory_mb, name or options")
        self._off(vm)
        self._limits(cpus or 1, memory_mb or 4)
        if name:
            usable_name(name, "the VM name")
            if any(other.name == name for other in self.vms()):
                raise EsxiError(f"a VM called '{name}' already exists")
        for key in options or {}:
            # Files, devices and identity have their own tools, which check what they do.
            if not re.fullmatch(r"[A-Za-z][\w.:-]*", key) or RESERVED.search(key):
                raise EsxiError(f"the option '{key}' cannot be set this way")

        def change(vmx: Vmx) -> None:
            for key, value in (options or {}).items():
                vmx[key] = value
            if cpus:
                vmx["numvcpus"] = cpus
                vmx["cpuid.coresPerSocket"] = cpus
            if memory_mb:
                vmx["memSize"] = memory_mb
            if name:
                vmx["displayName"] = name

        self._edit(vm, change)
        self._audit("reconfigure_vm", vm=vm.name, **changed)
        return {"vm": name or vm.name, "changed": changed}

    @changes_vm("full")
    def set_nic(
        self, vm: VmEntry, index: int | None, network: str, model: str | None
    ) -> dict[str, Any]:
        """Change a network card, or add one when no index is given."""
        self._off(vm)
        self._network(network)
        vmx = Vmx.parse(self._read(vm.path))
        used = [n for n in range(10) if vmx.is_true(f"ethernet{n}.present")]
        if index is None:
            free = [n for n in range(10) if n not in used]
            if not free:
                raise EsxiError(f"{vm.name} already has 10 network cards, which is the limit")
            number = free[0]
        elif index in used:
            number = index
        else:
            raise EsxiError(f"{vm.name} has no network card {index}. Known: {used}")

        def change(settings: Vmx) -> None:
            card = f"ethernet{number}"
            settings[f"{card}.networkName"] = network
            if index is None:
                settings[f"{card}.present"] = "TRUE"
                settings[f"{card}.addressType"] = "generated"
                settings[f"{card}.startConnected"] = "TRUE"
            if model or index is None:
                settings[f"{card}.virtualDev"] = model or "vmxnet3"

        self._edit(vm, change)
        self._audit("set_nic", vm=vm.name, index=number, network=network)
        return {"vm": vm.name, "index": number, "network": network}

    @changes_vm("full")
    def remove_nic(self, vm: VmEntry, index: int) -> dict[str, Any]:
        self._off(vm)
        if not Vmx.parse(self._read(vm.path)).is_true(f"ethernet{index}.present"):
            raise EsxiError(f"{vm.name} has no network card {index}")
        self._edit(vm, lambda vmx: vmx.drop(rf"ethernet{index}\..*"))
        self._audit("remove_nic", vm=vm.name, index=index)
        return {"vm": vm.name, "removed": index}

    @changes_vm("full")
    def set_autostart(
        self, vm: VmEntry, enable: bool, order: int, delay_seconds: int
    ) -> dict[str, Any]:
        manager = "hostsvc/autostartmanager"
        if enable:
            self._vim(f"{manager}/enable_autostart", 1)
        self._vim(
            f"{manager}/update_autostartentry", vm.id, "PowerOn" if enable else "None",
            delay_seconds, order, "guestShutdown" if enable else "systemDefault",
            delay_seconds, "systemDefault",
        )  # fmt: skip
        self._audit("set_autostart", vm=vm.name, enable=enable, order=order)
        return {"vm": vm.name, "autostart": enable}

    @changes_vm("full")
    def set_iso(self, vm: VmEntry, iso: str | None) -> dict[str, Any]:
        self._off(vm)
        image = self._iso(iso) if iso else ""

        def change(vmx: Vmx) -> None:
            drive = vmx.cdrom()
            if drive is None:
                raise EsxiError(f"{vm.name} has no CD drive")
            vmx[f"{drive}.deviceType"] = "cdrom-image" if image else "atapi-cdrom"
            vmx[f"{drive}.fileName"] = image or "emptyBackingString"
            vmx[f"{drive}.startConnected"] = "TRUE" if image else "FALSE"
            vmx[f"{drive}.clientDevice"] = "FALSE" if image else "TRUE"

        self._edit(vm, change)
        self._audit("set_iso", vm=vm.name, iso=iso)
        return {"vm": vm.name, "iso": iso}

    def register(self, path: str) -> dict[str, Any]:
        self.need("full")
        full = self._inside(path)
        if not full.endswith(".vmx") or not self._exists(full):
            raise EsxiError(f"there is no .vmx file at '{path}'")
        name = Vmx.parse(self._read(full)).get("displayName") or posixpath.basename(full)[:-4]
        if any(vm.path == full for vm in self.vms()):
            raise EsxiError(f"{name} is already in the inventory")
        with self.changing(f"register {name}", (f"name:{name}",)):
            vm_id = self._register(full, name)
        self._audit("register_vm", vm=name, path=path)
        return {"vm": name, "id": vm_id}

    @changes_vm("full")
    def unregister(self, vm: VmEntry) -> dict[str, Any]:
        self._off(vm)
        self._vim("vmsvc/unregister", vm.id)
        self._audit("unregister_vm", vm=vm.name)
        return {"vm": vm.name, "files_kept_at": f"[{vm.datastore}] {vm.file}"}

    @changes_vm("full")
    def delete_vm(self, vm: VmEntry, confirm: str) -> dict[str, Any]:
        self._confirmed(confirm, vm.name, f"{vm.name} and all its disks will be deleted for good")
        self._off(vm)
        shared = [f for f in Vmx.parse(self._read(vm.path)).disks().values() if "/" in f]
        if shared:
            raise EsxiError(
                f"{vm.name} uses disks outside its own folder ({', '.join(shared)}), and ESXi "
                "would delete them as well. Detach them first"
            )
        self._audit("delete_vm", vm=vm.name, folder=vm.folder)
        self._vim("vmsvc/destroy", vm.id, timeout=600)
        if any(v.id == vm.id for v in self.vms()):
            raise EsxiError(f"ESXi did not delete {vm.name}")
        return {"deleted": vm.name}
