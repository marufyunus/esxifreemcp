"""What every part of a host needs: running commands, finding things, rules and locks."""

from __future__ import annotations

import functools
import json
import posixpath
import re
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Concatenate, ParamSpec, TypeVar

from esxifreemcp.caller import caller
from esxifreemcp.config import HostConfig
from esxifreemcp.errors import EsxiError
from esxifreemcp.locks import Cache, Locks
from esxifreemcp.parsing import VmEntry, parse_csv, parse_power, parse_vms
from esxifreemcp.ssh import Ssh, quote

P = ParamSpec("P")
R = TypeVar("R")
H = TypeVar("H", bound="Base")

VOLUMES = "/vmfs/volumes"
LONG = 6 * 3600.0
# No spaces: vim-cmd splits its arguments again after the shell has done so.
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")


def usable_name(value: str, what: str) -> str:
    if not NAME.fullmatch(value) or value.endswith("."):
        raise EsxiError(
            f"{what} '{value}' is not usable. Use letters, digits, dots, dashes and underscores, "
            "80 characters at most"
        )
    return value


def changes_vm(
    level: str,
) -> Callable[[Callable[Concatenate[H, VmEntry, P], R]], Callable[Concatenate[H, str, P], R]]:
    """For methods that change one VM. They receive the VM, looked up and locked."""

    def wrap(
        method: Callable[Concatenate[H, VmEntry, P], R],
    ) -> Callable[Concatenate[H, str, P], R]:
        @functools.wraps(method)
        def locked(self: H, wanted: str, /, *args: P.args, **kwargs: P.kwargs) -> R:
            self.need(level)
            vm = self.find(wanted)
            what = f"{method.__name__.strip('_')} on {vm.name}"
            with self.changing(what, exclusive=(f"vm:{vm.id}",)):
                return method(self, self.unprotected(self.again(vm)), *args, **kwargs)

        return locked

    return wrap


class Base:
    def __init__(self, config: HostConfig, ssh: Ssh, audit_log: Path | None = None) -> None:
        self.config = config
        self.ssh = ssh
        self.locks = Locks()
        self._cache = Cache()
        self._thread = threading.local()
        self._audit_log = audit_log
        self._audit_lock = threading.Lock()

    @contextmanager
    def changing(
        self,
        what: str,
        exclusive: tuple[str, ...] = (),
        shared: tuple[str, ...] = ("host",),
        wait: float | None = None,
    ) -> Iterator[None]:
        """Hold what is being changed, and forget cached answers before and after."""
        with self.locks.hold(what, exclusive, shared, wait):
            self._cache.forget()
            self._thread.changing = getattr(self._thread, "changing", 0) + 1
            try:
                yield
            finally:
                self._thread.changing -= 1
                self._cache.forget()

    def again(self, vm: VmEntry) -> VmEntry:
        """Look a VM up once more. It may have changed while we waited for the lock."""
        for now in self.vms():
            if now.id == vm.id and now.name == vm.name:
                return now
        raise EsxiError(f"{vm.name} is gone, something else removed it")

    def need(self, level: str) -> None:
        if not caller.get().allows(level):
            raise EsxiError(
                f"the token '{caller.get().name}' only has {caller.get().access} access"
            )
        if not self.config.allows(level):
            raise EsxiError(
                f"not allowed on {self.config.name}. "
                + f"Its access level in the esxifreemcp configuration is '{self.config.access}', "
                f"this needs '{level}'"
            )

    def unprotected(self, vm: VmEntry) -> VmEntry:
        if vm.name in self.config.protected_vms:
            raise EsxiError(f"{vm.name} is on the protected_vms list, so it cannot be changed")
        return vm

    def _confirmed(self, given: str, expected: str, what: str) -> None:
        if given != expected:
            raise EsxiError(
                f"{what}. Ask the user first, then call again with confirm='{expected}'"
            )

    def _audit(self, action: str, /, **details: Any) -> None:
        if self._audit_log is None:
            return
        entry = {
            "time": datetime.now(UTC).isoformat(timespec="seconds"),
            "caller": caller.get().name,
            "host": self.config.name,
            "action": action,
            "details": details,
        }
        with self._audit_lock, self._audit_log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry) + "\n")

    def _vim(self, *words: object, timeout: float = 60) -> str:
        return self._faults(self.ssh.run(quote("vim-cmd", *words), timeout=timeout))

    @staticmethod
    def _faults(out: str) -> str:
        # vim-cmd often reports a fault and still exits with 0.
        fault = re.search(r"\((vim|vmodl)\.fault\.(\w+)\)", out)
        if fault:
            message = re.search(r'\bmsg = "([^"]+)"', out)
            raise EsxiError(f"ESXi reported {fault[2]}: {message[1] if message else 'no details'}")
        return out

    def _csv(self, *words: str) -> list[dict[str, str]]:
        return parse_csv(self._asked(quote("esxcli", "--formatter=csv", *words)))

    def _asked(self, command: str) -> str:
        """Run a command that only reads, or reuse an answer from moments ago.

        While this thread is changing something, it always asks the host itself.
        """
        if getattr(self._thread, "changing", 0):
            return self.ssh.run(command)
        with self._cache.ask(command) as answer:
            if answer.text is None:
                answer.text = self.ssh.run(command)
            return answer.text

    def _exists(self, path: str) -> bool:
        return "yes" in self.ssh.run(f"[ -e {quote(path)} ] && echo yes || echo no")

    def _read(self, path: str) -> str:
        return self.ssh.run(quote("cat", path))

    def _write(self, path: str, text: str) -> None:
        self.ssh.run(f"cat > {quote(path)}", stdin=text)

    def vms(self) -> list[VmEntry]:
        return parse_vms(self._faults(self._asked(quote("vim-cmd", "vmsvc/getallvms"))))

    def find(self, wanted: str) -> VmEntry:
        found = self.vms()
        exact = [vm for vm in found if vm.name == wanted]
        if not exact and wanted.isdigit():
            exact = [vm for vm in found if vm.id == int(wanted)]
        if len(exact) == 1:
            return exact[0]
        if exact:
            raise EsxiError(f"several VMs are called '{wanted}', use an id: "
                            f"{', '.join(str(v.id) for v in exact)}")  # fmt: skip
        raise EsxiError(
            f"there is no VM '{wanted}'. Known: {', '.join(v.name for v in found) or 'none'}"
        )

    def state(self, vm: VmEntry) -> str:
        return parse_power(self._vim("vmsvc/power.getstate", vm.id))

    def _off(self, vm: VmEntry) -> VmEntry:
        state = self.state(vm)
        if state != "off":
            raise EsxiError(f"{vm.name} must be powered off for this, it is {state}")
        return vm

    def _datastore(self, name: str) -> str:
        known = [d["name"] for d in self.datastores()]
        if name not in known:
            raise EsxiError(f"there is no datastore '{name}'. Known: {', '.join(known)}")
        return f"{VOLUMES}/{name}"

    def _inside(self, path: str) -> str:
        """Accept '[datastore] folder/file' or a full path, and keep it inside a datastore."""
        match = re.fullmatch(r"\[([^\]]+)\]\s*(.*)", path)
        full = f"{VOLUMES}/{match[1]}/{match[2]}" if match else path
        clean = posixpath.normpath(full)
        if ".." in full.split("/") or not clean.startswith(VOLUMES + "/"):
            raise EsxiError(
                f"'{path}' is not a datastore path. Example: [datastore1] iso/debian.iso"
            )
        return clean

    def _question(self, vm: VmEntry) -> str:
        text = self._vim("vmsvc/message", vm.id).strip()
        return "" if not text or text.startswith("No message") else text

    def datastores(self) -> list[dict[str, Any]]:
        rows = self._csv("storage", "filesystem", "list")
        return [
            {
                "name": row["VolumeName"],
                "type": row["Type"],
                "size_gb": round(int(row["Size"]) / 2**30, 1),
                "free_gb": round(int(row["Free"]) / 2**30, 1),
            }
            for row in rows
            if row.get("Mounted") == "true"
            and row.get("VolumeName")
            and row["Type"].upper().startswith(("VMFS", "NFS"))
        ]

    def _limits(self, cpus: int, memory_mb: int) -> None:
        if not 1 <= cpus <= self.config.max_vcpus:
            raise EsxiError(f"cpus must be between 1 and {self.config.max_vcpus} on this host")
        if memory_mb < 4 or memory_mb % 4:
            raise EsxiError("memory_mb must be a multiple of 4")

    def _network(self, name: str) -> str:
        rows = self._csv("network", "vswitch", "standard", "portgroup", "list")
        known = [row["Name"] for row in rows]
        if name not in known:
            raise EsxiError(f"there is no port group '{name}'. Known: {', '.join(known)}")
        return name

    def _iso(self, path: str) -> str:
        full = self._inside(path)
        if not full.lower().endswith(".iso") or not self._exists(full):
            raise EsxiError(f"there is no ISO image at '{path}'")
        return full

    def _register(self, path: str, name: str) -> int:
        out = self._vim("solo/registervm", path, name).strip()
        if not out.isdigit():
            raise EsxiError(f"ESXi did not register the VM: {out or 'no message'}")
        return int(out)
