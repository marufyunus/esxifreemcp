# ruff: noqa: E501
"""A stand-in for ssh and the ESXi host behind it.

Called like ssh, it runs the remote command in a local shell, with small imitations of
vim-cmd, esxcli and vmkfstools on the path. State lives in a folder.

    python fake_esxi.py STATE [ssh options] -- address command
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import struct
import subprocess
import sys
import time
from pathlib import Path

TOOLS = ("vim-cmd", "esxcli", "vmkfstools", "vmware", "hostname")
ROOT = Path(os.environ.get("FAKE_ESXI", "/nonexistent"))
VOLUMES = "/vmfs/volumes"


def create(root: Path) -> None:
    """Make a host with one datastore, two network cards and the usual first switch."""
    (root / "bin").mkdir(parents=True)
    for tool in TOOLS:
        script = root / "bin" / tool
        script.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{Path(__file__).resolve()}" @{tool} "$@"\n'
        )
        script.chmod(0o755)
    (root / "vmfs/volumes/datastore1/iso").mkdir(parents=True)
    (root / "vmfs/volumes/datastore1/iso/debian.iso").write_bytes(b"iso")
    (root / "log").mkdir()
    (root / "log/hostd.log").write_text("line one\nline two\n")
    state = {
        "vms": {}, "next": 1, "maintenance": False, "tools": True, "question": {},
        "switches": {"vSwitch0": {"mtu": 1500, "uplinks": ["vmnic0"]}},
        "groups": {"VM Network": ["vSwitch0", 0], "Management Network": ["vSwitch0", 0]},
        "vmk": {"vmk0": ["Management Network", 1500, "192.0.2.10", "255.255.255.0", "STATIC"]},
        "nfs": {}, "dns": ["192.0.2.1"], "search": [], "firewall": {"sshServer": [True, []],
        "nfsClient": [False, []]}, "calls": [], "fail": "", "slow": 0,
    }  # fmt: skip
    (root / "state.json").write_text(json.dumps(state))


@contextlib.contextmanager
def opened():
    with (ROOT / "state.json").open("r+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        state = json.load(handle)
        try:
            yield state
        finally:
            handle.seek(0)
            handle.truncate()
            json.dump(state, handle)


def real(path: str) -> Path:
    return (
        Path(path.replace(VOLUMES, f"{ROOT}{VOLUMES}")) if path.startswith(VOLUMES) else Path(path)
    )


def fail(text: str) -> None:
    print(text, file=sys.stderr)
    raise SystemExit(1)


def options(words: list[str]) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    key = ""
    for word in words:
        if word.startswith("--"):
            key = word[2:]
            found.setdefault(key, [])
        else:
            found[key].append(word)
    return found


# --- vim-cmd --------------------------------------------------------------------------


def vmx_of(vm: dict) -> dict[str, str]:
    text = real(vm["path"]).read_text()
    return {k.lower(): v for k, v in re.findall(r'^(\S+) = "(.*)"$', text, re.M)}


def show_tree(snapshots: list[dict], parent: int, dashes: str) -> None:
    for snap in [s for s in snapshots if s["parent"] == parent]:
        mark = "|-ROOT" if not parent else "|-CHILD"
        print(f"{dashes}{mark}")
        for label, value in (
            ("Name        ", snap["name"]), ("Id        ", snap["id"]),
            ("Desciption  ", snap["name"]), ("Created On  ", "12/26/2026 22:0:0"),
            ("State       ", "powered off"),
        ):  # fmt: skip
            print(f"{dashes}--Snapshot {label}: {value}")
        show_tree(snapshots, snap["id"], dashes + "--")


def fault(kind: str, text: str) -> None:
    print(f'({kind}) {{\n   faultCause = (vmodl.MethodFault) null, \n   msg = "{text}"\n}}')


def vim_cmd(verb: str, *words: str) -> None:
    group, _, verb = verb.partition("/")
    with opened() as state:
        vms = state["vms"]
        if verb == "getallvms":
            print(
                "Vmid       Name                 File                 Guest OS      Version   Annotation"
            )
            for number, vm in vms.items():
                store, _, file = vm["path"].removeprefix(VOLUMES + "/").partition("/")
                x = vmx_of(vm)
                print(f"{number:<6} {x['displayname']:<12}   [{store}] {file}   "
                      f"{x['guestos']}   vmx-{x['virtualhw.version']}   ")  # fmt: skip
            return
        if verb == "registervm":
            number = str(state["next"])
            state["next"] += 1
            vms[number] = {"path": words[0], "power": "off", "snaps": [], "snap": 0}
            print(number)
            return
        if group == "hostsvc":
            return
        if words[0] not in vms:
            fault("vmodl.fault.ManagedObjectNotFound", "Unable to find a VM")
            return
        vm = vms[words[0]]
        x = vmx_of(vm)
        if verb == "power.getstate":
            print("Retrieved runtime info")
            print({"on": "Powered on", "off": "Powered off", "suspended": "Suspended"}[vm["power"]])
        elif verb == "power.on":
            print("Powering on VM:")
            if state["fail"] == "power":
                print("Power on failed")
            elif words[0] in state["question"]:
                pass
            else:
                vm["power"] = "on"
        elif verb in ("power.shutdown", "power.reboot"):
            if not state["tools"]:
                fault("vim.fault.ToolsUnavailable", "VMware Tools is not running")
            elif verb == "power.shutdown":
                vm["power"] = "off"
        elif verb == "power.off":
            vm["power"] = "off"
        elif verb == "power.suspend":
            vm["power"] = "suspended"
        elif verb == "message":
            if len(words) == 3:
                del state["question"][words[0]]
                vm["power"] = "on"
            elif words[0] in state["question"]:
                print("Virtual machine message _vmx1:\nmsg.uuid.altered: Did you move or copy it?\n"
                      "0. Cancel\n1. I Moved It\n2. I Copied It")  # fmt: skip
            else:
                print("No message.")
        elif verb == "get.summary":
            print("Listsummary:\n\n(vim.vm.Summary) {\n   vm = 'vim.VirtualMachine:1', \n"
                  "   runtime = (vim.vm.RuntimeInfo) {\n      device = (vim.vm.DeviceRuntimeInfo) [\n"
                  "         (vim.vm.DeviceRuntimeInfo) {\n            key = 4000\n         }\n      ], \n"
                  '      bootTime = "2026-12-26T20:00:00Z", \n      host = <unset>\n   }, \n'
                  "   config = (vim.vm.Summary.ConfigSummary) {\n"
                  f"      memorySizeMB = {x['memsize']}, \n      numCpu = {x['numvcpus']}, \n"
                  '      annotation = "say \\"hi\\", {ok}"\n   }, \n'
                  "   quickStats = (vim.vm.Summary.QuickStats) {\n      overallCpuUsage = 25, \n"
                  "      guestMemoryUsage = 81, \n      uptimeSeconds = 60\n   }\n}")  # fmt: skip
        elif verb == "get.guest":
            print('Guest information:\n\n(vim.vm.GuestInfo) {\n   toolsRunningStatus = "guestToolsRunning", \n'
                  '   hostName = "web", \n   ipAddress = "192.0.2.50", \n   net = (vim.vm.GuestInfo.NicInfo) [\n'
                  '      (vim.vm.GuestInfo.NicInfo) {\n         network = "VM Network", \n'
                  '         ipAddress = (string) [\n            "192.0.2.50", \n            "fe80::1"\n         ], \n'
                  '         macAddress = "00:0c:29:00:00:01", \n         connected = true\n      }\n   ], \n'
                  "   screen = (vim.vm.GuestInfo.ScreenInfo) null\n}")  # fmt: skip
        elif verb == "snapshot.get":
            print("Get Snapshot:")
            show_tree(vm["snaps"], 0, "")
        elif verb == "snapshot.create":
            number = 1 + max([s["id"] for s in vm["snaps"]], default=0)
            vm["snaps"].append({"id": number, "name": words[1], "parent": vm["snap"]})
            vm["snap"] = number
            print("Create Snapshot:")
        elif verb == "snapshot.remove":
            gone = next(s for s in vm["snaps"] if s["id"] == int(words[1]))
            vm["snaps"].remove(gone)
            for snap in vm["snaps"]:
                if snap["parent"] == gone["id"]:
                    snap["parent"] = gone["parent"]
        elif verb == "snapshot.revert":
            vm["snap"] = int(words[1])
        elif verb == "unregister":
            del vms[words[0]]
        elif verb == "destroy":
            subprocess.run(["rm", "-r", real(vm["path"]).parent], check=True)
            del vms[words[0]]
        elif verb != "reload":
            fail(f"unknown command {verb}")


# --- esxcli ---------------------------------------------------------------------------


def table(columns: str, rows: list[tuple]) -> None:
    print(columns + ",")
    for row in rows:
        print(",".join(f'"{c}"' if "," in str(c) else str(c) for c in row) + ",")


def esxcli(*all_words: str) -> None:
    words = [w for w in all_words if w != "--formatter=csv"]
    split = next((i for i, w in enumerate(words) if w.startswith("-")), len(words))
    verb, o = " ".join(words[:split]), options(words[split:])
    one = {key: (values or [""])[0] for key, values in o.items()}
    with opened() as s:
        s["calls"].append(" ".join(words))
        if s["fail"] and s["fail"] in " ".join(words):
            fail("Unable to complete: simulated")
        standard = "network vswitch standard "
        if verb == "storage filesystem list":
            rows = [("/vmfs/volumes/1", "datastore1", "1", "true", "VMFS-6", 2**40, 2**39)]
            rows += [(f"/vmfs/volumes/{n}", n, n, "true", "NFS", 2**40, 2**39) for n in s["nfs"]]
            rows.append(("/vmfs/volumes/2", "OSDATA", "2", "true", "VFFS", 2**30, 2**29))
            table("Mount Point,VolumeName,UUID,Mounted,Type,Size,Free", rows)
        elif verb == standard + "list":
            table(
                "MTU,Name,Uplinks",
                [(v["mtu"], n, ", ".join(v["uplinks"])) for n, v in s["switches"].items()],
            )
        elif verb == standard + "add":
            s["switches"][one["vswitch-name"]] = {"mtu": 1500, "uplinks": []}
        elif verb == standard + "remove":
            del s["switches"][one["vswitch-name"]]
        elif verb == standard + "set":
            s["switches"][one["vswitch-name"]]["mtu"] = int(one["mtu"])
        elif verb == standard + "uplink add":
            s["switches"][one["vswitch-name"]]["uplinks"].append(one["uplink-name"])
        elif verb == standard + "uplink remove":
            s["switches"][one["vswitch-name"]]["uplinks"].remove(one["uplink-name"])
        elif verb == standard + "portgroup list":
            table(
                "ActiveClients,Name,VLANID,VirtualSwitch",
                [
                    (int(n in [k[0] for k in s["vmk"].values()]), n, g[1], g[0])
                    for n, g in s["groups"].items()
                ],
            )
        elif verb == standard + "portgroup add":
            s["groups"][one["portgroup-name"]] = [one["vswitch-name"], 0]
        elif verb == standard + "portgroup set":
            s["groups"][one["portgroup-name"]][1] = int(one["vlan-id"])
        elif verb == standard + "portgroup remove":
            del s["groups"][one["portgroup-name"]]
        elif verb == "network nic list":
            table(
                "AdminStatus,Description,LinkStatus,Name,Speed",
                [
                    ("Up", "Intel, X550", "Up", "vmnic0", 1000),
                    ("Up", "Intel, X550", "Up", "vmnic1", 1000),
                ],
            )
        elif verb == "network ip interface list":
            table("MTU,Name,Portgroup", [(k[1], n, k[0]) for n, k in s["vmk"].items()])
        elif verb == "network ip interface ipv4 get":
            table(
                "AddressType,IPv4Address,IPv4Netmask,Name",
                [(k[4], k[2], k[3], n) for n, k in s["vmk"].items()],
            )
        elif verb == "network ip interface add":
            s["vmk"][one["interface-name"]] = [one["portgroup-name"], int(one["mtu"]), "", "", ""]
        elif verb == "network ip interface ipv4 set":
            s["vmk"][one["interface-name"]][2:] = [
                one.get("ipv4", ""),
                one.get("netmask", ""),
                one["type"].upper(),
            ]
        elif verb == "network ip interface remove":
            del s["vmk"][one["interface-name"]]
        elif verb == "network ip dns server list":
            print("   DNSServers: " + ", ".join(s["dns"]))
        elif verb == "network ip dns search list":
            print("   DNSSearch Domains: " + ", ".join(s["search"]))
        elif verb == "network ip dns server add":
            s["dns"].append(one["server"])
        elif verb == "network ip dns server remove":
            s["dns"].remove(one["server"])
        elif verb == "network firewall ruleset list":
            table("Enabled,Name", [(str(r[0]).lower(), n) for n, r in s["firewall"].items()])
        elif verb == "network firewall ruleset allowedip list":
            n = one["ruleset-id"]
            table("AllowedIPAddresses,Ruleset", [(", ".join(s["firewall"][n][1]) or "All", n)])
        elif verb == "network firewall ruleset allowedip add":
            s["firewall"][one["ruleset-id"]][1].append(one["ip-address"])
        elif verb == "network firewall ruleset set" and "enabled" in one:
            s["firewall"][one["ruleset-id"]][0] = one["enabled"] == "true"
        elif verb == "storage nfs add":
            s["nfs"][one["volume-name"]] = one["share"]
            (ROOT / "vmfs/volumes" / one["volume-name"]).mkdir(exist_ok=True)
        elif verb == "storage nfs remove":
            del s["nfs"][one["volume-name"]]
        elif verb == "system maintenanceMode get":
            print("Enabled" if s["maintenance"] else "Disabled")
        elif verb == "system maintenanceMode set":
            s["maintenance"] = one["enable"] == "true"
        elif verb == "hardware cpu global get":
            print("   CPU Packages: 1\n   CPU Cores: 8\n   CPU Threads: 16")
        elif verb == "hardware memory get":
            print("   Physical Memory: 68719476736 Bytes\n   NUMA Node Count: 1")
        elif verb == "hardware platform get":
            print("Platform Information\n   Product Name: Example Server\n   Vendor Name: Example")
        elif verb.endswith("list"):
            print(f"listing {verb}")


# --- vmkfstools -----------------------------------------------------------------------


def write_disk(target: Path, sectors: int, kind: str, data: bytes) -> None:
    if target.exists():
        fail("Failed to create virtual disk: The file already exists")
    flat = target.with_name(target.stem + "-flat.vmdk")
    thin = 'ddb.thinProvisioned = "1"\n' if kind == "thin" else ""
    target.write_text(
        '# Disk DescriptorFile\nversion=1\ncreateType="vmfs"\n\n# Extent description\n'
        f'RW {sectors} VMFS "{flat.name}"\n\n# The Disk Data Base\n{thin}'
    )
    flat.write_bytes(data)


def vmkfstools(*words: str) -> None:
    with opened() as state:
        state["calls"].append("vmkfstools " + " ".join(words))
        slow, broken = state["slow"], state["fail"] == "vmkfstools"
    time.sleep(slow)
    if broken:
        fail("Failed to clone disk: There is not enough space on the file system")
    action, first = words[0], words[1]
    kind = words[words.index("-d") + 1] if "-d" in words else ""
    target = Path(words[-1])
    if action == "-c":
        unit = {"G": 2**30, "M": 2**20}[first[-1]]
        write_disk(target, int(first[:-1]) * unit // 512, kind, b"")
    elif action == "-i":
        head = Path(first).read_bytes()
        if head[:4] == b"KDMV":
            if struct.unpack("<I", head[4:8])[0] < 3 and b"streamOptimized" in head:
                fail("Not a supported disk format (sparse VMDK version too old)")
            write_disk(target, struct.unpack("<Q", head[12:20])[0], kind, head)
        else:
            text = head.decode()
            source = Path(first).with_name(re.search(r'VMFS "(.+)"', text)[1])
            write_disk(target, int(re.search(r"RW (\d+)", text)[1]), kind, source.read_bytes())
    elif action == "-X":
        text = target.read_text()
        target.write_text(re.sub(r"RW \d+", f"RW {int(first[:-1]) * 2**21}", text))
    elif action == "-U":
        if not target.exists():
            fail("Failed to delete virtual disk: The system cannot find the file")
        target.with_name(target.stem + "-flat.vmdk").unlink()
        target.unlink()


# --- ssh ------------------------------------------------------------------------------


def ssh(root: Path, words: list[str]) -> int:
    address, command = words[words.index("--") + 1 :]
    if address == "192.0.2.99":
        print("Host key verification failed.", file=sys.stderr)
        return 255
    command = command.replace(VOLUMES, f"{root}{VOLUMES}").replace("/var/log", f"{root}/log")
    env = {
        **os.environ,
        "FAKE_ESXI": str(root),
        "PATH": f"{root}/bin:{os.environ['PATH']}",
        "SSH_CONNECTION": "192.0.2.5 50000 192.0.2.10 22",
    }
    return subprocess.run(["sh", "-c", command], env=env, check=False).returncode


if __name__ == "__main__":
    if sys.argv[1].startswith("@"):
        name, rest = sys.argv[1][1:], sys.argv[2:]
        # The shell saw real paths. Names stored in the state are those of the host.
        if name == "vim-cmd":
            vim_cmd(*[w.replace(str(ROOT), "") for w in rest])
        elif name == "vmware":
            print("VMware ESXi 8.0.3 build-24677879")
        elif name == "hostname":
            print("esxi01")
        else:
            {"esxcli": esxcli, "vmkfstools": vmkfstools}[name](*rest)
    else:
        raise SystemExit(ssh(Path(sys.argv[1]), sys.argv[2:]))
