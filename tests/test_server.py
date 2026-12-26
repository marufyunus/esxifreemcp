from __future__ import annotations

import os
import re
import sys
import threading
import time
from pathlib import Path

import anyio
import pytest
from mcp import Client, StdioServerParameters

import fake_esxi
from conftest import Lab
from esxifreemcp import config
from esxifreemcp.cli import main
from esxifreemcp.errors import EsxiError
from esxifreemcp.locks import Cache, Locks


def test_access_levels(lab: Lab) -> None:
    lab.vm()
    everything = set(lab.tools())
    lab.configure(access="operate")
    operate = set(lab.tools())
    assert {"power_vm", "create_snapshot", "change_many"} <= operate
    assert not {"delete_vm", "create_vm", "create_vswitch", "esxcli_run"} & operate
    lab.configure(access="read")
    read = set(lab.tools())
    assert read < operate < everything
    assert "change_many" not in read
    assert "not a read-only tool" in lab.refused("query_many", calls=[{"tool": "power_vm"}])


def test_protected_vms(lab: Lab) -> None:
    lab.vm("router")
    lab.configure(protected_vms=["router"])
    for tool, more in (
        ("power_vm", {"action": "on"}), ("delete_vm", {"confirm": "router"}),
        ("reconfigure_vm", {"cpus": 1}), ("add_disk", {"size_gb": 1}),
        ("convert_disk", {"device": "scsi0:0", "disk_format": "thick"}),
    ):  # fmt: skip
        assert "protected_vms" in lab.refused(tool, vm="router", **more)
        assert "protected_vms" in lab.refused(tool, vm="1", **more)
    assert lab("list_vms")[0]["protected"]


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("deploy an OVA appliance", "deploy_ovf"),
        ("add a vlan", "create_port_group"),
        ("create a switch", "create_vswitch"),
        ("make a disk bigger, expand disk", "grow_disk"),
        ("change thin provisioning to thick", "convert_disk"),
        ("copy a template", "clone_vm"),
        ("reboot the server", "host_power"),
        ("more memory", "reconfigure_vm"),
        ("nfs share", "mount_nfs"),
        ("dns", "set_dns"),
    ],
)
def test_find_tools(lab: Lab, query: str, expected: str) -> None:
    found = lab("find_tools", query=query)
    assert expected in [tool["tool"] for tool in found[:3]]
    assert "properties" in found[0]["arguments"]


def test_search_mode_hides_but_keeps_tools(lab: Lab) -> None:
    lab.configure({"tools": "search"})
    assert len(lab.tools()) == 9
    out = lab("change_many", calls=[{"tool": "create_vswitch", "arguments": {"name": "vSwitch5"}}])
    assert out[0]["result"]["name"] == "vSwitch5"


def test_batches_run_side_by_side(lab: Lab) -> None:
    lab.set(slow=1)
    start = time.monotonic()
    calls = [
        {"tool": "create_vm", "arguments": {"name": f"n{i}", "datastore": "datastore1",
                                            "network": "VM Network"}}
        for i in range(4)
    ]  # fmt: skip
    out = lab("change_many", calls=calls)
    assert all(result["ok"] for result in out), out
    assert time.monotonic() - start < 3.9
    assert len({result["result"]["id"] for result in out}) == 4
    asked = lab(
        "query_many", calls=[{"tool": "vm_info", "arguments": {"vm": f"n{i}"}} for i in range(4)]
    )
    assert [a["result"]["name"] for a in asked] == ["n0", "n1", "n2", "n3"]


def test_batches_in_order_stop_at_a_failure(lab: Lab) -> None:
    out = lab(
        "change_many",
        in_order=True,
        calls=[
            {"tool": "create_vswitch", "arguments": {"name": "vSwitch1"}},
            {"tool": "delete_vswitch", "arguments": {"name": "vSwitch1"}},
            {"tool": "create_vswitch", "arguments": {"name": "vSwitch2"}},
        ],
    )
    assert [r.get("ok") for r in out] == [True, False, None]
    assert "confirm='vSwitch1'" in out[1]["error"]
    assert out[2]["skipped"]
    lab.refused("change_many", calls=[{"tool": "change_many", "arguments": {"calls": []}}])


def test_the_same_name_is_made_once(lab: Lab) -> None:
    lab.set(slow=0.5)
    call = {"tool": "create_vm", "arguments": {"name": "web", "datastore": "datastore1",
                                               "network": "VM Network"}}  # fmt: skip
    out = lab("change_many", calls=[call, call, call])
    assert sorted(r["ok"] for r in out) == [False, False, True]
    assert lab.store("web/web.vmdk").exists()


def test_changes_to_one_vm_do_not_overwrite_each_other(lab: Lab) -> None:
    lab.vm()
    calls = [{"tool": "add_disk", "arguments": {"vm": "web", "size_gb": n}} for n in (1, 2, 3)]
    calls.append({"tool": "reconfigure_vm", "arguments": {"vm": "web", "memory_mb": 512}})
    assert all(r["ok"] for r in lab("change_many", calls=calls))
    info = lab("vm_info", vm="web")
    assert len(info["disks"]) == 4
    assert info["memory_mb"] == 512


def test_locks() -> None:
    locks = Locks(wait=0.05)
    with locks.hold("copy", ("a",), ("host",)):
        with locks.hold("other", ("b",), ("host",)):
            pass
        with pytest.raises(EsxiError, match="'copy' is still running"), locks.hold("x", ("a",)):
            pass
        with pytest.raises(EsxiError, match="busy"), locks.hold("reboot", ("host",)):
            pass
    with locks.hold("reboot", ("host",)):
        pass


def test_cache_shares_and_forgets() -> None:
    cache, asked = Cache(), []

    def ask() -> None:
        with cache.ask("q") as answer:
            if answer.text is None:
                asked.append(1)
                time.sleep(0.1)
                answer.text = "yes"

    threads = [threading.Thread(target=ask) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(asked) == 1
    with cache.ask("late") as answer:
        cache.forget()  # something changed while this question was on its way
        answer.text = "old"
    with cache.ask("late") as answer:
        assert answer.text is None


def test_unknown_host_key_is_explained(lab: Lab) -> None:
    lab.configure(address="192.0.2.99")
    assert "Connect once by hand" in lab.refused("list_vms")


@pytest.mark.parametrize(
    "host",
    [
        {}, {"address": "-oProxyCommand=x"}, {"address": "a", "user": "-x"}, {"address": "a b"},
        {"address": "a", "access": "all"}, {"address": "a", "typo": 1},
        {"address": "a", "port": "x"},
    ],
)  # fmt: skip
def test_bad_configuration(host: dict) -> None:
    with pytest.raises(EsxiError):
        config.parse({"hosts": {"lab": host}})


def test_command_line(lab: Lab, tmp_path: Path, monkeypatch, capsys) -> None:
    file = tmp_path / "c" / "config.toml"
    assert main(["-c", str(file), "init"]) == 0
    servers = file.with_name("servers.json")
    assert os.name == "nt" or servers.stat().st_mode & 0o077 == 0
    monkeypatch.setenv("ESXI2_PASSWORD", "s3cret")
    loaded = config.load(file)
    assert loaded.hosts["esxi1"].auth == "ssh_key"
    assert loaded.hosts["esxi2"].password == "s3cret"
    assert "s3cret" not in repr(loaded)
    assert main(["-c", str(file), "init"]) == 2
    monkeypatch.setattr(config, "load", lambda path, inventory: lab.config)
    assert main(["check"]) == 0
    assert "ok    lab: VMware ESXi 8.0.3" in capsys.readouterr().out


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_real_server_process(lab: Lab, tmp_path: Path, mode: str) -> None:
    file = tmp_path / "config.toml"
    file.write_text(
        '[hosts.lab]\naddress = "192.0.2.10"\n[server]\n'
        f"ssh_command = ['{sys.executable}', '{fake_esxi.__file__}', '{lab.root}']\n"
    )
    server = StdioServerParameters(
        command=sys.executable, args=["-m", "esxifreemcp", "-c", str(file)],
        env={"PYTHONPATH": str(Path(__file__).parents[1] / "src")},
    )  # fmt: skip

    async def go() -> None:
        async with Client(server, mode=mode) as client:
            result = await client.call_tool("host_info", {})
            assert result.structured_content["hostname"] == "esxi01"

    anyio.run(go)


def test_the_reference_lists_every_tool(lab: Lab) -> None:
    text = (Path(__file__).parents[1] / "docs/tools.md").read_text()
    assert sorted(re.findall(r"^### `(\w+)`", text, re.M)) == sorted(lab.tools())
