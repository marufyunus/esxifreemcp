"""The host itself: information, maintenance, power, time, firewall and esxcli."""

from __future__ import annotations

import re
from typing import Any

from esxifreemcp.errors import EsxiError
from esxifreemcp.host.vms import Vms
from esxifreemcp.ssh import quote

LOGS = ("hostd", "vmkernel", "vmkwarning", "syslog", "auth", "shell", "vobd", "esxupdate")


class System(Vms):
    def info(self) -> dict[str, Any]:
        marks = {
            "version": quote("vmware", "-v"),
            "name": quote("hostname"),
            "uptime": quote("uptime"),
            "maintenance": quote("esxcli", "system", "maintenanceMode", "get"),
            "cpu": quote("esxcli", "hardware", "cpu", "global", "get"),
            "memory": quote("esxcli", "hardware", "memory", "get"),
            "platform": quote("esxcli", "hardware", "platform", "get"),
        }
        script = "; ".join(f"echo '@@{key}'; {command}" for key, command in marks.items())
        parts = dict(
            (block.partition("\n")[0].strip(), block.partition("\n")[2].strip())
            for block in self.ssh.run(script, check=False).split("@@")[1:]
        )

        def pick(part: str, label: str) -> str:
            match = re.search(rf"^\s*{label}:\s*(.+)$", parts.get(part, ""), re.M)
            return match[1].strip() if match else ""

        memory = re.match(r"\d+", pick("memory", "Physical Memory"))
        return {
            "host": self.config.name,
            "hostname": parts.get("name", ""),
            "version": parts.get("version", ""),
            "maintenance_mode": parts.get("maintenance", "").strip() == "Enabled",
            "vendor": pick("platform", "Vendor Name"),
            "model": pick("platform", "Product Name"),
            "cpu_packages": pick("cpu", "CPU Packages"),
            "cpu_cores": pick("cpu", "CPU Cores"),
            "cpu_threads": pick("cpu", "CPU Threads"),
            "memory_gb": round(int(memory[0]) / 2**30, 1) if memory else None,
            "uptime": parts.get("uptime", ""),
            "access": self.config.access,
            "protected_vms": list(self.config.protected_vms),
        }

    def browse(self, path: str) -> list[dict[str, Any]]:
        out = self.ssh.run(quote("ls", "-lA", self._inside(path) + "/"))
        found = []
        for line in out.splitlines():
            parts = line.split(None, 8)
            if len(parts) == 9 and parts[4].isdigit():
                name = parts[8].partition(" -> ")[0]
                kind = {"d": "folder", "l": "link"}.get(line[0], "file")
                found.append({"name": name, "kind": kind, "bytes": int(parts[4])})
        return found

    def log(self, name: str, lines: int) -> str:
        if name not in LOGS:
            raise EsxiError(f"unknown log, choose one of: {', '.join(LOGS)}")
        return self.ssh.run(quote("tail", "-n", max(1, min(lines, 500)), f"/var/log/{name}.log"))

    def esxcli(self, words: list[str]) -> str:
        """Any esxcli command that only reads: its verb has to be 'get' or 'list'."""
        split = next((i for i, w in enumerate(words) if w.startswith("-")), len(words))
        verbs, options = words[:split], words[split:]
        if len(verbs) < 2 or verbs[-1] not in ("get", "list"):
            raise EsxiError("only esxcli commands that end in 'get' or 'list' are allowed here")
        if not all(re.fullmatch(r"[A-Za-z0-9]+", word) for word in verbs):
            raise EsxiError("that does not look like an esxcli command")
        return self.ssh.run(quote("esxcli", *verbs, *options))[:60_000]

    def run_esxcli(self, words: list[str], confirm: str) -> str:
        """Any esxcli command at all, for what has no tool of its own."""
        self.need("full")
        if not words or not re.fullmatch(r"[A-Za-z0-9]+", words[0]):
            raise EsxiError(
                "give the words that follow 'esxcli', such as ['system', 'module', ...]"
            )
        command = quote("esxcli", *words)
        self._confirmed(confirm, self.config.name, f"This will run: {command}")
        with self.changing(command, ("esxcli",)):
            self._audit("esxcli", command=command)
            return self.ssh.run(command, timeout=600)[:60_000] or "done"

    def set_advanced(self, option: str, value: int | str) -> dict[str, Any]:
        self.need("full")
        if not re.fullmatch(r"(/[A-Za-z0-9_.-]+)+", option):
            raise EsxiError("options look like /Net/TcpipHeapSize")
        kind = "--int-value" if isinstance(value, int) else "--string-value"
        base = ("esxcli", "system", "settings", "advanced")
        with self.changing(f"set_advanced_option {option}", ("esxcli",)):
            before = self.ssh.run(quote(*base, "list", "--option", option))
            self.ssh.run(quote(*base, "set", "--option", option, kind, value))
        self._audit("set_advanced_option", option=option, value=value)
        return {"option": option, "value": value, "before": before.strip()}

    def _running(self) -> list[str]:
        return [str(vm["name"]) for vm in self.list_vms() if vm["power"] != "off"]

    def maintenance(self, enable: bool) -> dict[str, Any]:
        self.need("full")
        value = "true" if enable else "false"
        with self.changing("set_maintenance_mode", ("host",), ()):
            if enable and (busy := self._running()):
                raise EsxiError(f"shut these VMs down first: {', '.join(busy)}")
            self.ssh.run(
                quote("esxcli", "system", "maintenanceMode", "set", "--enable", value), timeout=120
            )
        self._audit("maintenance_mode", enable=enable)
        return {"maintenance_mode": enable}

    def host_power(self, action: str, reason: str, confirm: str) -> dict[str, Any]:
        self.need("full")
        effect = (
            "This restarts the whole server"
            if action == "reboot"
            else "This turns the whole server off, and it cannot be turned on again from here"
        )
        self._confirmed(confirm, self.config.name, effect)
        if not self.info()["maintenance_mode"]:
            raise EsxiError("put the host in maintenance mode first")
        verb = "reboot" if action == "reboot" else "poweroff"
        with self.changing(f"host {action}", ("host",), ()):
            self._audit("host_power", action=action, reason=reason)
            command = ("esxcli", "system", "shutdown", verb, "--delay", 10)
            self.ssh.run(quote(*command, "--reason", reason or "requested through MCP"))
        after = " It stays in maintenance mode after the restart." if action == "reboot" else ""
        return {"done": f"{action} starts in 10 seconds.{after}"}
