"""Virtual disks and datastores: formats, space, growth and NFS."""

from __future__ import annotations

import posixpath
import re
import time
from collections.abc import Callable
from typing import Any

from esxifreemcp.errors import EsxiError
from esxifreemcp.host.base import LONG, VOLUMES, changes_vm, usable_name
from esxifreemcp.host.vms import Vms
from esxifreemcp.jobs import Job
from esxifreemcp.parsing import VmEntry, Vmx, disk_gigabytes
from esxifreemcp.ssh import quote

FORMATS = {"thin": "thin", "thick": "zeroedthick", "eager": "eagerzeroedthick"}


class Disks(Vms):
    # --- Looking ----------------------------------------------------------------------

    def disk_report(self, wanted: str | None) -> dict[str, Any]:
        """Provisioned and really used space of every disk, and how far datastores are promised."""
        chosen = [self.find(wanted)] if wanted else self.vms()
        script = []
        for vm in chosen:
            folder = quote(vm.folder)
            script.append(
                f"echo '@@VM {vm.id}'; for d in {folder}/*.vmdk; do "
                'case "$d" in *-flat.vmdk|*-delta.vmdk) continue;; '
                "*-sesparse.vmdk|*-ctk.vmdk) continue;; esac; "
                '[ -f "$d" ] || continue; echo "@@DISK ${d##*/}"; head -c 4096 "$d"; echo; '
                'b="${d%.vmdk}"; for e in "$b-flat.vmdk" "$b-delta.vmdk" "$b-sesparse.vmdk"; do '
                '[ -f "$e" ] && du -k "$e" | sed "s/^/@@USED /"; done; done'
            )
        out = self.ssh.run("; ".join(script) or "true", timeout=300, check=False)
        by_id = {vm.id: vm for vm in chosen}
        disks: list[dict[str, Any]] = []
        promised: dict[str, float] = {}
        for block in out.split("@@VM ")[1:]:
            number, _, rest = block.partition("\n")
            vm = by_id[int(number)]
            for part in rest.split("@@DISK ")[1:]:
                file, _, text = part.partition("\n")
                used = sum(int(kb) for kb in re.findall(r"^@@USED (\d+)", text, re.M))
                try:
                    size = disk_gigabytes(text)
                except ValueError:
                    continue
                disks.append(
                    {
                        "vm": vm.name,
                        "file": f"[{vm.datastore}] {posixpath.dirname(vm.file)}/{file}",
                        "format": _format(text),
                        "size_gb": size,
                        "used_gb": round(used / 2**20, 2),
                    }
                )
                if _format(text) != "snapshot":
                    promised[vm.datastore] = promised.get(vm.datastore, 0) + size
        report: dict[str, Any] = {"disks": disks}
        if wanted is None:
            report["datastores"] = [
                {
                    **store,
                    "promised_gb": round(promised.get(store["name"], 0), 1),
                    "promised_percent": round(
                        100 * promised.get(store["name"], 0) / max(store["size_gb"], 0.1)
                    ),
                }
                for store in self.datastores()
            ]
        return report

    # --- Changing disks ---------------------------------------------------------------

    def _disk(self, vm: VmEntry, device: str) -> tuple[str, str]:
        """File name and full path of an attached disk."""
        disks = Vmx.parse(self._read(vm.path)).disks()
        if device not in disks:
            raise EsxiError(f"{vm.name} has no disk {device}. Known: {', '.join(disks)}")
        return disks[device], posixpath.join(vm.folder, disks[device])

    def _simple(self, vm: VmEntry) -> None:
        self._off(vm)
        if self._snapshots(vm):
            raise EsxiError(f"{vm.name} has snapshots, delete them first")

    @changes_vm("full")
    def add_disk(self, vm: VmEntry, size_gb: int, kind: str) -> dict[str, Any]:
        if not 1 <= size_gb <= 62_000:
            raise EsxiError("size_gb must be between 1 and 62000")
        self._off(vm)
        vmx = Vmx.parse(self._read(vm.path))
        if not vmx.is_true("scsi0.present"):
            raise EsxiError(f"{vm.name} has no SCSI controller to attach a disk to")
        # Unit 7 belongs to the controller itself.
        free = [u for u in range(16) if u != 7 and not vmx.is_true(f"scsi0:{u}.present")]
        if not free:
            raise EsxiError(f"all places on the SCSI controller of {vm.name} are taken")
        unit, file = free[0], self._new_file(vm)
        self.ssh.run(
            quote("vmkfstools", "-c", f"{size_gb}G", "-d", FORMATS[kind], f"{vm.folder}/{file}"),
            timeout=LONG if kind == "eager" else 900,
        )

        def change(settings: Vmx) -> None:
            settings[f"scsi0:{unit}.present"] = "TRUE"
            settings[f"scsi0:{unit}.deviceType"] = "scsi-hardDisk"
            settings[f"scsi0:{unit}.fileName"] = file

        self._edit(vm, change)
        self._audit("add_disk", vm=vm.name, file=file, size_gb=size_gb, format=kind)
        return {"vm": vm.name, "device": f"scsi0:{unit}", "file": file, "size_gb": size_gb}

    def _new_file(self, vm: VmEntry) -> str:
        for number in range(1, 1000):
            file = f"{posixpath.basename(vm.folder)}_{number}.vmdk"
            if not self._exists(f"{vm.folder}/{file}"):
                return file
        raise EsxiError("no free disk name was found")

    @changes_vm("full")
    def grow_disk(self, vm: VmEntry, device: str, size_gb: int) -> dict[str, Any]:
        self._simple(vm)
        _, path = self._disk(vm, device)
        now = disk_gigabytes(self._read(path))
        if size_gb <= now:
            raise EsxiError(f"the disk has {now:g} GB, and disks can only grow")
        self.ssh.run(quote("vmkfstools", "-X", f"{size_gb}G", path), timeout=900)
        self._vim("vmsvc/reload", vm.id)
        self._audit("grow_disk", vm=vm.name, device=device, size_gb=size_gb)
        note = "the guest still has to extend its partition and file system"
        return {"vm": vm.name, "device": device, "size_gb": size_gb, "note": note}

    @changes_vm("full")
    def remove_disk(
        self, vm: VmEntry, device: str, delete_file: bool, confirm: str
    ) -> dict[str, Any]:
        self._simple(vm)
        file, path = self._disk(vm, device)
        if delete_file:
            if "/" in file:
                raise EsxiError("this disk is outside the VM's folder, so its file is kept")
            self._confirmed(confirm, vm.name, f"The disk {file} and its contents will be deleted")
        self._edit(vm, lambda vmx: vmx.drop(re.escape(device) + r"\..*"))
        if delete_file:
            self.ssh.run(quote("vmkfstools", "-U", path), timeout=600)
        self._audit("remove_disk", vm=vm.name, device=device, file=file, deleted=delete_file)
        return {"vm": vm.name, "removed": device, "file": file, "file_deleted": delete_file}

    def prepare_convert(
        self, wanted: str, device: str, kind: str
    ) -> tuple[str, Callable[[Job], Any]]:
        """Copy a disk into another format, switch the VM to the copy, then drop the original."""
        self.need("full")
        vm = self.unprotected(self.find(wanted))
        file, path = self._disk(vm, device)
        if "/" in file:
            raise EsxiError("this disk is outside the VM's folder, so it is not converted")
        if _format(self._read(path)) == kind:
            raise EsxiError(f"{device} is already {kind}")

        @changes_vm("full")
        def convert(self: Disks, vm: VmEntry, job: Job) -> dict[str, Any]:
            self._simple(vm)
            if self._disk(vm, device)[0] != file:
                raise EsxiError("the disk changed while waiting, nothing was converted")
            text = self._read(path)
            store = next(d for d in self.datastores() if d["name"] == vm.datastore)
            if kind != "thin" and store["free_gb"] < disk_gigabytes(text):
                raise EsxiError(f"{vm.datastore} has only {store['free_gb']} GB free")
            copy = self._new_file(vm)
            target = f"{vm.folder}/{copy}"
            job.step = f"copying {file} as {kind}"
            try:
                self.ssh.run(
                    quote("vmkfstools", "-i", path, "-d", FORMATS[kind], target), timeout=LONG
                )
                self._edit(vm, lambda vmx: vmx.__setitem__(f"{device}.fileName", copy))
            except EsxiError:
                if self._disk(vm, device)[0] == file:
                    self.ssh.run(quote("vmkfstools", "-U", target), check=False, timeout=600)
                raise
            job.step = "removing the old copy"
            self.ssh.run(quote("vmkfstools", "-U", path), timeout=600)
            self._audit("convert_disk", vm=vm.name, device=device, format=kind)
            return {"vm": vm.name, "device": device, "format": kind, "file": copy}

        return f"Convert {device} of {vm.name} to {kind}", lambda job: convert(self, wanted, job)

    def prepare_reclaim(self, wanted: str, device: str) -> tuple[str, Callable[[Job], Any]]:
        self.need("full")
        vm = self.unprotected(self.find(wanted))
        _, path = self._disk(vm, device)
        if _format(self._read(path)) != "thin":
            raise EsxiError(f"{device} is not a thin disk, so there is nothing to give back")

        @changes_vm("full")
        def reclaim(self: Disks, vm: VmEntry, job: Job) -> dict[str, Any]:
            self._simple(vm)
            job.step = "looking for empty blocks"
            flat = quote(path.removesuffix(".vmdk") + "-flat.vmdk")
            before = int(self.ssh.run(f"du -k {flat}").split()[0])
            self.ssh.run(quote("vmkfstools", "-K", path), timeout=LONG)
            after = int(self.ssh.run(f"du -k {flat}").split()[0])
            self._audit("reclaim_disk", vm=vm.name, device=device)
            return {
                "vm": vm.name,
                "used_gb_before": round(before / 2**20, 2),
                "used_gb_after": round(after / 2**20, 2),
            }

        return f"Reclaim space in {device} of {vm.name}", lambda job: reclaim(self, wanted, job)

    # --- Datastores -------------------------------------------------------------------

    def prepare_unmap(self, datastore: str) -> tuple[str, Callable[[Job], Any]]:
        self.need("full")
        self._datastore(datastore)

        def work(job: Job) -> dict[str, Any]:
            job.step = "telling the storage which blocks are free"
            with self.changing(f"unmap {datastore}", (f"datastore:{datastore}",)):
                self.ssh.run(
                    quote("esxcli", "storage", "vmfs", "unmap", "--volume-label", datastore),
                    timeout=LONG,
                )
            self._audit("reclaim_datastore", datastore=datastore)
            return {"datastore": datastore, "done": True}

        return f"Reclaim free blocks of {datastore}", work

    def mount_nfs(self, name: str, server: str, share: str, read_only: bool) -> dict[str, Any]:
        self.need("full")
        usable_name(name, "the datastore name")
        if server.startswith("-") or not share.startswith("/"):
            raise EsxiError("give the server's address, and a share that starts with /")
        words = ["esxcli", "storage", "nfs", "add", "--host", server, "--share", share,
                 "--volume-name", name]  # fmt: skip
        with self.changing(f"mount {name}", (f"datastore:{name}",)):
            self.ssh.run(quote(*words, *(["--readonly"] if read_only else [])), timeout=120)
            self._audit("mount_nfs", name=name, server=server, share=share)
        return next((d for d in self.datastores() if d["name"] == name), {"name": name})

    def unmount_nfs(self, name: str, confirm: str) -> dict[str, Any]:
        self.need("full")
        self._datastore(name)
        users = [vm.name for vm in self.vms() if vm.datastore == name]
        if users:
            raise EsxiError(f"these VMs are on {name}: {', '.join(users)}")
        self._confirmed(confirm, name, f"The host will no longer see {name}. Its files are kept")
        with self.changing(f"unmount {name}", (f"datastore:{name}",)):
            self.ssh.run(
                quote("esxcli", "storage", "nfs", "remove", "--volume-name", name), timeout=120
            )
            self._audit("unmount_nfs", name=name)
        return {"unmounted": name}

    def rescan(self) -> list[dict[str, Any]]:
        self.need("full")
        with self.changing("rescan storage", ("storage",)):
            self.ssh.run(
                quote("esxcli", "storage", "core", "adapter", "rescan", "--all")
                + " && " + quote("esxcli", "storage", "filesystem", "rescan"),
                timeout=600,
            )  # fmt: skip
        time.sleep(1)
        return self.datastores()

    def delete_image(self, path: str, confirm: str) -> dict[str, Any]:
        self.need("full")
        full = self._iso(path)
        file = posixpath.basename(full)
        used = (
            quote("grep", "-lF", "--", full[len(VOLUMES) :]) + f" {VOLUMES}/*/*/*.vmx 2>/dev/null"
        )
        if self.ssh.run(used, check=False).strip():
            raise EsxiError(f"{file} is inserted in a VM, eject it first")
        self._confirmed(confirm, file, f"{file} will be deleted from the datastore")
        self.ssh.run(quote("rm", full))
        self._audit("delete_iso", path=path)
        return {"deleted": path}


def _format(descriptor: str) -> str:
    if re.search(r"^parentFileNameHint\s*=", descriptor, re.M):
        return "snapshot"
    if re.search(r'^ddb\.thinProvisioned\s*=\s*"1"', descriptor, re.M):
        return "thin"
    return "thick"
