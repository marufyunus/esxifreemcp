from __future__ import annotations

import json

import pytest

from conftest import Lab


def test_info(lab: Lab) -> None:
    info = lab("host_info")
    assert (info["version"], info["cpu_cores"], info["memory_gb"]) == (
        "VMware ESXi 8.0.3 build-24677879", "8", 64,
    )  # fmt: skip
    assert [d["name"] for d in lab("list_datastores")] == ["datastore1"]
    assert "line two" in lab("host_log", log="hostd")
    lab.refused("host_log", log="../../etc/shadow")


def test_switches_and_port_groups(lab: Lab) -> None:
    made = lab("create_vswitch", name="vSwitch1", uplinks=["vmnic1"], mtu=9000)
    assert made == {"name": "vSwitch1", "mtu": 9000, "uplinks": ["vmnic1"]}
    assert lab("create_port_group", name="Servers 20", vswitch="vSwitch1", vlan=20)["vlan"] == 20
    assert lab("update_port_group", name="Servers 20", vlan=30, promiscuous=True)["vlan"] == 30
    assert "--allow-promiscuous true" in " ".join(lab.state["calls"])
    lab("update_vswitch", name="vSwitch1", remove_uplinks=["vmnic1"], forged_transmits=False)
    vmk = lab("create_vmkernel", port_group="Servers 20", ip="10.0.0.5", services=["vmotion"])
    assert (vmk["name"], vmk["ip"]) == ("vmk1", "10.0.0.5")
    assert "in use" in lab.refused("delete_vswitch", name="vSwitch1", confirm="vSwitch1")
    lab("delete_vmkernel", name="vmk1", confirm="vmk1")
    assert "Servers 20" in lab.refused("delete_vswitch", name="vSwitch1")
    lab("delete_vswitch", name="vSwitch1", confirm="vSwitch1")
    assert [s["name"] for s in lab("list_networks")["switches"]] == ["vSwitch0"]


def test_half_made_switch_is_removed(lab: Lab) -> None:
    lab.set(fail="--mtu")
    lab.refused("create_vswitch", name="vSwitch1", mtu=9000)
    assert list(lab.state["switches"]) == ["vSwitch0"]


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("delete_vswitch", {"name": "vSwitch0", "confirm": "vSwitch0"}),
        ("update_vswitch", {"name": "vSwitch0", "remove_uplinks": ["vmnic0"]}),
        ("update_vswitch", {"name": "vSwitch0", "load_balancing": "ip_hash"}),
        ("update_port_group", {"name": "Management Network", "vlan": 5}),
        ("delete_vmkernel", {"name": "vmk0", "confirm": "vmk0"}),
        ("delete_port_group", {"name": "Management Network", "confirm": "Management Network"}),
    ],
)
def test_the_way_in_is_protected(lab: Lab, tool: str, arguments: dict) -> None:
    before = {k: v for k, v in lab.state.items() if k != "calls"}
    assert "lock everyone out" in lab.refused(tool, **arguments)
    assert {k: v for k, v in lab.state.items() if k != "calls"} == before


def test_replacing_the_uplink_of_the_first_switch(lab: Lab) -> None:
    out = lab("update_vswitch", name="vSwitch0", add_uplinks=["vmnic1"])
    assert out["uplinks"] == ["vmnic0", "vmnic1"]
    out = lab("update_vswitch", name="vSwitch0", remove_uplinks=["vmnic0"])
    assert out["uplinks"] == ["vmnic1"]


def test_names_time_and_firewall(lab: Lab) -> None:
    lab("set_dns", hostname="esx1.example.com", dns_servers=["192.0.2.53"])
    assert lab.state["dns"] == ["192.0.2.53"]
    lab("set_ntp", servers=["pool.ntp.org"])
    assert "--server pool.ntp.org --enabled true" in " ".join(lab.state["calls"])
    lab("set_firewall_rule", ruleset="nfsClient", enabled=True, allowed_ips=["10.0.0.0/24"])
    assert lab.state["firewall"]["nfsClient"] == [True, ["10.0.0.0/24"]]
    assert "cut off SSH" in lab.refused("set_firewall_rule", ruleset="sshServer", enabled=False)
    lab.refused("set_firewall_rule", ruleset="nfsClient", enabled=True, allowed_ips=["x;y"])


def test_nfs(lab: Lab) -> None:
    made = lab("mount_nfs", name="nas", server="192.0.2.20", share="/export/vms")
    assert made["type"] == "NFS"
    lab.refused("unmount_nfs", name="nas")
    lab("unmount_nfs", name="nas", confirm="nas")
    assert len(lab("rescan_storage")) == 1
    assert lab("reclaim_datastore", datastore="datastore1")["state"] == "finished"


def test_esxcli(lab: Lab) -> None:
    assert "listing" in lab("esxcli_read", command=["software", "vib", "list"])
    for command in (["system", "shutdown", "reboot"], ["vm", "list; reboot", "list"], ["list"]):
        lab.refused("esxcli_read", command=command)
    text = lab.refused("esxcli_run", command=["system", "syslog", "reload"])
    assert "This will run: esxcli system syslog reload" in text
    lab("esxcli_run", command=["system", "syslog", "reload"], confirm="lab")
    assert lab.state["calls"][-1] == "system syslog reload"


def test_host_power(lab: Lab) -> None:
    lab.vm(power_on=True)
    assert "web" in lab.refused("set_maintenance_mode", enable=True)
    lab("power_vm", vm="web", action="force_off")
    assert "confirm='lab'" in lab.refused("host_power", action="reboot")
    assert "maintenance mode first" in lab.refused("host_power", action="reboot", confirm="lab")
    lab("set_maintenance_mode", enable=True)
    lab("host_power", action="reboot", reason="patches; now", confirm="lab")
    assert "system shutdown reboot --delay 10 --reason patches; now" in lab.state["calls"]
    log = [json.loads(line) for line in lab.audit.read_text().splitlines()]
    assert log[-1]["action"] == "host_power"
    assert log[-1]["details"]["action"] == "reboot"
