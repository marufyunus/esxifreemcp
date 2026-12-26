"""Virtual switches, port groups, VMkernel interfaces and the host's own network settings."""

from __future__ import annotations

import ipaddress
import re
from typing import Any

from esxifreemcp.errors import EsxiError
from esxifreemcp.host.base import Base, usable_name
from esxifreemcp.ssh import quote

BALANCING = {"port_id": "portid", "ip_hash": "iphash", "mac": "mac", "explicit": "explicit"}
SERVICES = {
    "management": "Management",
    "vmotion": "VMotion",
    "fault_tolerance": "faultToleranceLogging",
    "provisioning": "vSphereProvisioning",
}
SWITCH = ("network", "vswitch", "standard")
GROUP = (*SWITCH, "portgroup")


def _address(text: str) -> str:
    """An IP address or network, or a clear error."""
    try:
        ipaddress.ip_network(text, strict=False)
    except ValueError as exc:
        raise EsxiError(str(exc)) from exc
    return text


def _flag(value: bool) -> str:
    return "true" if value else "false"


def _words(text: str) -> list[str]:
    return [word for word in re.split(r"[,\s]+", text) if word]


class Network(Base):
    def _do(self, *words: object) -> None:
        self.ssh.run(quote("esxcli", *words), timeout=120)

    # --- Looking ----------------------------------------------------------------------

    def switches(self) -> list[dict[str, Any]]:
        return [
            {"name": row["Name"], "mtu": int(row["MTU"]), "uplinks": _words(row["Uplinks"])}
            for row in self._csv(*SWITCH, "list")
        ]

    def port_groups(self) -> list[dict[str, Any]]:
        return [
            {
                "name": row["Name"],
                "vswitch": row["VirtualSwitch"],
                "vlan": int(row["VLANID"]),
                "active_clients": int(row["ActiveClients"]),
            }
            for row in self._csv(*GROUP, "list")
        ]

    def interfaces(self) -> list[dict[str, Any]]:
        addresses = {
            row["Name"]: row for row in self._csv("network", "ip", "interface", "ipv4", "get")
        }
        return [
            {
                "name": row["Name"],
                "port_group": row["Portgroup"],
                "mtu": int(row["MTU"]),
                "ip": addresses.get(row["Name"], {}).get("IPv4Address", ""),
                "netmask": addresses.get(row["Name"], {}).get("IPv4Netmask", ""),
                "assigned_by": addresses.get(row["Name"], {}).get("AddressType", ""),
            }
            for row in self._csv("network", "ip", "interface", "list")
        ]

    def networks(self) -> dict[str, Any]:
        return {
            "switches": self.switches(),
            "port_groups": self.port_groups(),
            "vmkernel_interfaces": self.interfaces(),
            "physical_nics": [
                {
                    "name": row["Name"],
                    "link": row.get("LinkStatus") or row.get("Link", ""),
                    "speed_mbps": row.get("Speed", ""),
                    "description": row.get("Description", ""),
                }
                for row in self._csv("network", "nic", "list")
            ],
        }

    # --- Rules ------------------------------------------------------------------------

    def _switch(self, name: str) -> dict[str, Any]:
        known = self.switches()
        for switch in known:
            if switch["name"] == name:
                return switch
        raise EsxiError(f"no vSwitch '{name}'. Known: {', '.join(s['name'] for s in known)}")

    def _group(self, name: str) -> dict[str, Any]:
        known = self.port_groups()
        for group in known:
            if group["name"] == name:
                return group
        raise EsxiError(f"no port group '{name}'. Known: {', '.join(g['name'] for g in known)}")

    def _lifeline(self) -> dict[str, str]:
        """The interface, port group and switch that carry this very SSH connection."""
        used = self.ssh.run('echo "$SSH_CONNECTION"').split()
        address = used[2] if len(used) == 4 else ""
        interfaces = self.interfaces()
        mine = [i for i in interfaces if i["ip"] and i["ip"] == address] or [
            i for i in interfaces if i["name"] == "vmk0"
        ]
        if not mine:
            return {"interface": "", "port_group": "", "switch": ""}
        group = str(mine[0]["port_group"])
        switch = next((g["vswitch"] for g in self.port_groups() if g["name"] == group), "")
        return {"interface": str(mine[0]["name"]), "port_group": group, "switch": str(switch)}

    def _keep(self, kind: str, name: str) -> None:
        if self._lifeline()[kind] == name:
            raise EsxiError(
                f"{name} carries the connection to this host, so this would lock everyone out. "
                "Do it on the console of the host"
            )

    def _group_name(self, name: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,79}", name):
            raise EsxiError(
                "a port group name takes letters, digits, spaces, dots, dashes and underscores"
            )
        return name

    @staticmethod
    def _vlan(vlan: int) -> int:
        if not 0 <= vlan <= 4095:
            raise EsxiError("vlan must be 0 for none, 1 to 4094, or 4095 to pass all VLANs on")
        return vlan

    @staticmethod
    def _mtu(mtu: int) -> int:
        if not 1280 <= mtu <= 9000:
            raise EsxiError("mtu must be between 1280 and 9000")
        return mtu

    def _security(
        self,
        prefix: tuple[str, ...],
        option: str,
        name: str,
        promiscuous: bool | None,
        mac_changes: bool | None,
        forged_transmits: bool | None,
    ) -> None:
        words: list[str] = []
        for flag, value in (
            ("--allow-promiscuous", promiscuous),
            ("--allow-mac-change", mac_changes),
            ("--allow-forged-transmits", forged_transmits),
        ):
            if value is not None:
                words += [flag, _flag(value)]
        if words:
            self._do(*prefix, "policy", "security", "set", option, name, *words)

    # --- Switches ---------------------------------------------------------------------

    def create_switch(self, name: str, uplinks: list[str], mtu: int) -> dict[str, Any]:
        self.need("full")
        usable_name(name, "the vSwitch name")
        self._mtu(mtu)
        with self.changing(f"create_vswitch {name}", ("network",)):
            if any(switch["name"] == name for switch in self.switches()):
                raise EsxiError(f"a vSwitch called '{name}' already exists")
            self._uplinks_free(uplinks)
            self._do(*SWITCH, "add", "--vswitch-name", name)
            try:
                for uplink in uplinks:
                    self._do(*SWITCH, "uplink", "add", "--uplink-name", uplink,
                             "--vswitch-name", name)  # fmt: skip
                if mtu != 1500:
                    self._do(*SWITCH, "set", "--vswitch-name", name, "--mtu", mtu)
            except EsxiError:
                self.ssh.run(
                    quote("esxcli", *SWITCH, "remove", "--vswitch-name", name), check=False
                )
                raise
        self._audit("create_vswitch", name=name, uplinks=uplinks, mtu=mtu)
        return self._switch(name)

    def _uplinks_free(self, uplinks: list[str]) -> None:
        cards = {row["Name"] for row in self._csv("network", "nic", "list")}
        for uplink in uplinks:
            if uplink not in cards:
                raise EsxiError(f"no network card '{uplink}'. Known: {', '.join(sorted(cards))}")
            for switch in self.switches():
                if uplink in switch["uplinks"]:
                    raise EsxiError(f"{uplink} already belongs to {switch['name']}")

    def update_switch(
        self,
        name: str,
        mtu: int | None,
        add_uplinks: list[str],
        remove_uplinks: list[str],
        active_uplinks: list[str],
        standby_uplinks: list[str],
        load_balancing: str | None,
        promiscuous: bool | None,
        mac_changes: bool | None,
        forged_transmits: bool | None,
    ) -> dict[str, Any]:
        self.need("full")
        with self.changing(f"update_vswitch {name}", ("network",)):
            have = list(self._switch(name)["uplinks"])
            if strangers := [u for u in remove_uplinks if u not in have]:
                raise EsxiError(f"{name} has no uplink {', '.join(strangers)}")
            self._uplinks_free(add_uplinks)
            final = [u for u in [*have, *add_uplinks] if u not in remove_uplinks]
            if strangers := [u for u in [*active_uplinks, *standby_uplinks] if u not in final]:
                raise EsxiError(f"{', '.join(strangers)} would not be an uplink of {name}")
            if remove_uplinks or active_uplinks or load_balancing == "ip_hash":
                still = active_uplinks or [u for u in final if u in have]
                if not set(still) & set(have) or load_balancing == "ip_hash":
                    # ip_hash needs a port channel on the physical switch to work at all.
                    self._keep("switch", name)
            if mtu is not None:
                self._do(*SWITCH, "set", "--vswitch-name", name, "--mtu", self._mtu(mtu))
            for uplink in add_uplinks:
                self._do(*SWITCH, "uplink", "add", "--uplink-name", uplink,
                         "--vswitch-name", name)  # fmt: skip
            failover: list[str] = []
            if active_uplinks:
                failover += ["--active-uplinks", ",".join(active_uplinks)]
            if standby_uplinks:
                failover += ["--standby-uplinks", ",".join(standby_uplinks)]
            if load_balancing:
                failover += ["--load-balancing", BALANCING[load_balancing]]
            if failover:
                self._do(*SWITCH, "policy", "failover", "set", "--vswitch-name", name, *failover)
            self._security(
                SWITCH, "--vswitch-name", name, promiscuous, mac_changes, forged_transmits
            )
            for uplink in remove_uplinks:
                self._do(*SWITCH, "uplink", "remove", "--uplink-name", uplink,
                         "--vswitch-name", name)  # fmt: skip
        self._audit("update_vswitch", name=name, uplinks=final, mtu=mtu)
        return self._switch(name)

    def delete_switch(self, name: str, confirm: str) -> dict[str, Any]:
        self.need("full")
        with self.changing(f"delete_vswitch {name}", ("network",)):
            self._switch(name)
            self._keep("switch", name)
            groups = [g for g in self.port_groups() if g["vswitch"] == name]
            if busy := [g["name"] for g in groups if g["active_clients"]]:
                raise EsxiError(f"these port groups are in use: {', '.join(busy)}")
            extra = (
                f" with its port groups {', '.join(g['name'] for g in groups)}" if groups else ""
            )
            self._confirmed(confirm, name, f"{name}{extra} will be deleted")
            for group in groups:
                self._do(*GROUP, "remove", "--portgroup-name", group["name"],
                         "--vswitch-name", name)  # fmt: skip
            self._do(*SWITCH, "remove", "--vswitch-name", name)
        self._audit("delete_vswitch", name=name)
        return {"deleted": name}

    # --- Port groups ------------------------------------------------------------------

    def create_group(self, name: str, switch: str, vlan: int) -> dict[str, Any]:
        self.need("full")
        self._group_name(name)
        self._vlan(vlan)
        with self.changing(f"create_port_group {name}", ("network",)):
            self._switch(switch)
            if any(group["name"] == name for group in self.port_groups()):
                raise EsxiError(f"a port group called '{name}' already exists")
            self._do(*GROUP, "add", "--portgroup-name", name, "--vswitch-name", switch)
            if vlan:
                self._do(*GROUP, "set", "--portgroup-name", name, "--vlan-id", vlan)
        self._audit("create_port_group", name=name, vswitch=switch, vlan=vlan)
        return self._group(name)

    def update_group(
        self,
        name: str,
        vlan: int | None,
        promiscuous: bool | None,
        mac_changes: bool | None,
        forged_transmits: bool | None,
    ) -> dict[str, Any]:
        self.need("full")
        with self.changing(f"update_port_group {name}", ("network",)):
            self._group(name)
            if vlan is not None:
                self._keep("port_group", name)
                self._do(*GROUP, "set", "--portgroup-name", name, "--vlan-id", self._vlan(vlan))
            self._security(
                GROUP, "--portgroup-name", name, promiscuous, mac_changes, forged_transmits
            )
        self._audit("update_port_group", name=name, vlan=vlan)
        return self._group(name)

    def delete_group(self, name: str, confirm: str) -> dict[str, Any]:
        self.need("full")
        with self.changing(f"delete_port_group {name}", ("network",)):
            group = self._group(name)
            self._keep("port_group", name)
            if group["active_clients"]:
                raise EsxiError(f"{name} is in use by {group['active_clients']} clients")
            self._confirmed(
                confirm, name, f"{name} will be deleted. VMs that are off may still refer to it"
            )
            self._do(*GROUP, "remove", "--portgroup-name", name,
                     "--vswitch-name", group["vswitch"])  # fmt: skip
        self._audit("delete_port_group", name=name)
        return {"deleted": name}

    # --- VMkernel interfaces ----------------------------------------------------------

    def create_interface(
        self, group: str, ip: str | None, netmask: str | None, mtu: int, services: list[str]
    ) -> dict[str, Any]:
        self.need("full")
        self._mtu(mtu)
        if ip:
            _address(ip)
            _address(f"{ip}/{netmask}")
        with self.changing(f"create_vmkernel on {group}", ("network",)):
            self._group(group)
            taken = {i["name"] for i in self.interfaces()}
            name = next(f"vmk{n}" for n in range(256) if f"vmk{n}" not in taken)
            base = ("network", "ip", "interface")
            self._do(*base, "add", "--interface-name", name, "--portgroup-name", group,
                     "--mtu", mtu)  # fmt: skip
            try:
                address = ["--type", "static", "--ipv4", ip, "--netmask", netmask] if ip else [
                    "--type", "dhcp"]  # fmt: skip
                self._do(*base, "ipv4", "set", "--interface-name", name, *address)
                for service in services:
                    self._do(*base, "tag", "add", "--interface-name", name,
                             "--tagname", SERVICES[service])  # fmt: skip
            except EsxiError:
                self.ssh.run(
                    quote("esxcli", *base, "remove", "--interface-name", name), check=False
                )
                raise
        self._audit("create_vmkernel", name=name, port_group=group, ip=ip or "dhcp")
        return next(i for i in self.interfaces() if i["name"] == name)

    def delete_interface(self, name: str, confirm: str) -> dict[str, Any]:
        self.need("full")
        with self.changing(f"delete_vmkernel {name}", ("network",)):
            if name not in {i["name"] for i in self.interfaces()}:
                raise EsxiError(f"there is no VMkernel interface '{name}'")
            self._keep("interface", name)
            self._confirmed(confirm, name, f"{name} and the services on it will stop")
            self._do("network", "ip", "interface", "remove", "--interface-name", name)
        self._audit("delete_vmkernel", name=name)
        return {"deleted": name}

    # --- Names, time and firewall -----------------------------------------------------

    def set_names(
        self, hostname: str | None, dns_servers: list[str] | None, search: list[str] | None
    ) -> dict[str, Any]:
        self.need("full")
        name = r"[A-Za-z0-9]([A-Za-z0-9.-]{0,252})"
        for value in [*([hostname] if hostname else []), *(search or [])]:
            if not re.fullmatch(name, value):
                raise EsxiError(f"'{value}' is not a valid name")
        for server in dns_servers or []:
            _address(server)
        dns = ("network", "ip", "dns")
        with self.changing("set_dns", ("network",)):
            if hostname:
                self._do("system", "hostname", "set", "--fqdn" if "." in hostname else "--host",
                         hostname)  # fmt: skip
            for wanted, kind, option in (
                (dns_servers, "server", "--server"),
                (search, "search", "--domain"),
            ):
                if wanted is None:
                    continue
                text = self.ssh.run(quote("esxcli", *dns, kind, "list"))
                have = _words(text.partition(":")[2])
                for value in [v for v in wanted if v not in have]:
                    self._do(*dns, kind, "add", option, value)
                for value in [v for v in have if v not in wanted]:
                    self._do(*dns, kind, "remove", option, value)
        self._audit("set_dns", hostname=hostname, dns_servers=dns_servers, search=search)
        return {"hostname": hostname, "dns_servers": dns_servers, "search_domains": search}

    def set_ntp(self, servers: list[str]) -> dict[str, Any]:
        self.need("full")
        for server in servers:
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.:-]*", server):
                raise EsxiError(f"'{server}' is not a valid server")
        words = [word for server in servers for word in ("--server", server)]
        with self.changing("set_ntp", ("network",)):
            self._do("system", "ntp", "set", *words, "--enabled", _flag(bool(servers)))
        self._audit("set_ntp", servers=servers)
        return {"ntp_servers": servers, "enabled": bool(servers)}

    def set_firewall(
        self, ruleset: str, enabled: bool, allowed_ips: list[str] | None, confirm: str
    ) -> dict[str, Any]:
        self.need("full")
        base = ("network", "firewall", "ruleset")
        for address in allowed_ips or []:
            _address(address)
        with self.changing(f"set_firewall_rule {ruleset}", ("network",)):
            known = {row["Name"] for row in self._csv(*base, "list")}
            if ruleset not in known:
                raise EsxiError(f"no firewall rule '{ruleset}'. Known: {', '.join(sorted(known))}")
            if ruleset == "sshServer" and (not enabled or allowed_ips is not None):
                self._confirmed(confirm, self.config.name, "This can cut off SSH to the host")
            if allowed_ips is not None:
                # Add the addresses before the rule starts to depend on them.
                rows = self._csv(*base, "allowedip", "list", "--ruleset-id", ruleset)
                have = {a for row in rows for a in _words(row.get("AllowedIPAddresses", ""))}
                for address in [a for a in allowed_ips if a not in have]:
                    self._do(*base, "allowedip", "add", "--ruleset-id", ruleset,
                             "--ip-address", address)  # fmt: skip
                self._do(*base, "set", "--ruleset-id", ruleset, "--allowed-all",
                         _flag(not allowed_ips))  # fmt: skip
                for address in [a for a in have if a not in allowed_ips and a != "All"]:
                    self._do(*base, "allowedip", "remove", "--ruleset-id", ruleset,
                             "--ip-address", address)  # fmt: skip
            self._do(*base, "set", "--ruleset-id", ruleset, "--enabled", _flag(enabled))
        self._audit("set_firewall_rule", ruleset=ruleset, enabled=enabled, allowed_ips=allowed_ips)
        return {"ruleset": ruleset, "enabled": enabled, "allowed_ips": allowed_ips or "all"}
