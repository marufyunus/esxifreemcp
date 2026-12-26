from __future__ import annotations

import json

import pytest

from conftest import Lab
from esxifreemcp.parsing import Vmx


def settings(lab: Lab, name: str) -> Vmx:
    return Vmx.parse(lab.store(f"{name}/{name}.vmx").read_text())


def test_life_of_a_vm(lab: Lab) -> None:
    made = lab.vm(cpus=4, memory_mb=4096, disk_gb=30, iso="[datastore1] iso/debian.iso")
    assert made == {"vm": "web", "id": 1, "folder": "[datastore1] web"}
    assert settings(lab, "web").get("sata0:0.fileName") == "/vmfs/volumes/datastore1/iso/debian.iso"
    assert lab("power_vm", vm="web", action="on")["power"] == "on"

    info = lab("vm_info", vm="web")
    assert (info["cpus"], info["memory_mb"], info["ip_address"]) == (4, 4096, "192.0.2.50")
    assert info["disks"] == [{"device": "scsi0:0", "file": "web.vmdk", "size_gb": 30}]
    assert info["networks"][0]["ip"] == ["192.0.2.50", "fe80::1"]

    assert "must be powered off" in lab.refused("delete_vm", vm="web", confirm="web")
    assert lab("power_vm", vm="web", action="shutdown")["power"] == "off"
    assert "confirm='web'" in lab.refused("delete_vm", vm="web")
    assert lab("list_vms")[0]["name"] == "web"
    lab("delete_vm", vm="web", confirm="web")
    assert lab("list_vms") == []
    assert not lab.store("web").exists()


@pytest.mark.parametrize(
    "change",
    [
        {"name": "a b"}, {"name": "../up"}, {"name": "x;reboot"}, {"name": "-rf"},
        {"datastore": "none"}, {"network": "none"}, {"cpus": 9}, {"memory_mb": 1023},
        {"guest_os": 'x"\n'}, {"iso": "[datastore1] ../../etc/x.iso"}, {"iso": "/etc/passwd"},
    ],
)  # fmt: skip
def test_bad_requests_leave_nothing_behind(lab: Lab, change: dict) -> None:
    good = {"name": "web", "datastore": "datastore1", "network": "VM Network"}
    lab.refused("create_vm", **{**good, **change})
    assert [p.name for p in lab.store().iterdir()] == ["iso"]


def test_failed_creation_is_undone(lab: Lab) -> None:
    lab.set(fail="vmkfstools")
    assert "not enough space" in lab.refused(
        "create_vm", name="web", datastore="datastore1", network="VM Network"
    )
    assert not lab.store("web").exists()


def test_an_existing_folder_is_never_touched(lab: Lab) -> None:
    lab.store("web").mkdir()
    lab.store("web/precious").write_text("x")
    lab.refused("create_vm", name="web", datastore="datastore1", network="VM Network")
    assert lab.store("web/precious").exists()


def test_clone_with_cloud_init(lab: Lab) -> None:
    lab.vm("template")
    path = lab.store("template/template.vmx")
    path.write_text(path.read_text() + 'uuid.bios = "56 4d"\nethernet0.generatedAddress = "00"\n')
    lab.store("template/template.nvram").write_text("nv")
    done = lab(
        "clone_vm", source="template", name="web1", hostname="web1", cpus=1,
        user_data='#cloud-config\nusers: ["a"]\n', network_config={"version": 2}, power_on=True,
    )  # fmt: skip
    assert done["state"] == "finished"
    assert done["result"]["power"] == "on"
    vmx = settings(lab, "web1")
    assert "uuid.bios" not in vmx
    assert "ethernet0.generatedAddress" not in vmx
    assert vmx.disks() == {"scsi0:0": "web1.vmdk"}
    assert vmx["numvcpus"] == "1"
    import base64

    meta = json.loads(base64.b64decode(vmx["guestinfo.metadata"]))
    assert meta["local-hostname"] == "web1"
    assert meta["network"] == {"version": 2}
    assert b'users: ["a"]' in base64.b64decode(vmx["guestinfo.userdata"])


def test_a_running_or_snapshotted_vm_is_not_cloned(lab: Lab) -> None:
    lab.vm("template")
    lab("create_snapshot", vm="template", name="s1")
    assert "has snapshots" in lab.refused("clone_vm", source="template", name="web")
    lab("power_vm", vm="template", action="on")
    assert "powered off" in lab.refused("clone_vm", source="template", name="web")


def test_failed_clone_is_undone(lab: Lab) -> None:
    lab.vm("template")
    lab.set(fail="vmkfstools")
    assert "not enough space" in lab.refused("clone_vm", source="template", name="web")
    assert not lab.store("web").exists()
    assert lab.store("template/template.vmdk").exists()


def test_snapshots(lab: Lab) -> None:
    lab.vm()
    assert lab("create_snapshot", vm="web", name="one")["snapshot_id"] == 1
    lab("create_snapshot", vm="web", name="two")
    tree = lab("list_snapshots", vm="web")
    assert (tree[0]["name"], tree[0]["children"][0]["name"]) == ("one", "two")
    lab.refused("revert_snapshot", vm="web", snapshot_id=1)
    assert lab("revert_snapshot", vm="web", snapshot_id=1, confirm="web")["reverted_to"] == "one"
    assert "no snapshot with id 7" in lab.refused("delete_snapshot", vm="web", snapshot_id=7)
    assert lab("delete_snapshot", vm="web", snapshot_id=1, confirm="web")["state"] == "finished"
    assert [s["name"] for s in lab("list_snapshots", vm="web")] == ["two"]


def test_questions_and_failures_at_power_on(lab: Lab) -> None:
    lab.vm()
    lab.set(question={"1": True})
    out = lab("power_vm", vm="web", action="on", wait_seconds=5)
    assert "I Copied It" in out["waiting_for_answer"]
    assert lab("answer_question", vm="web", message_id="_vmx1", choice=2)["power"] == "on"
    lab("power_vm", vm="web", action="force_off")
    lab.set(fail="power")
    assert "Power on failed" in lab("power_vm", vm="web", action="on", wait_seconds=5)["note"]


def test_shutdown_without_tools_explains_itself(lab: Lab) -> None:
    lab.vm(power_on=True)
    lab.set(tools=False)
    assert "force_off" in lab.refused("power_vm", vm="web", action="shutdown")


def test_settings_and_cards(lab: Lab) -> None:
    lab.vm()
    lab("reconfigure_vm", vm="web", cpus=8, name="shop", options={"vhv.enable": "TRUE"})
    vmx = settings(lab, "web")
    assert (vmx["numvcpus"], vmx["displayName"], vmx["vhv.enable"]) == ("8", "shop", "TRUE")
    assert lab.store("web/web.vmx.bak").exists()
    for key in ("scsi0:0.fileName", "ethernet0.present", "nvram", "serial0.fileName", "uuid.bios"):
        assert "cannot be set" in lab.refused("reconfigure_vm", vm="shop", options={key: "x"})
    assert lab("set_nic", vm="shop", network="VM Network")["index"] == 1
    lab("set_nic", vm="shop", network="Management Network", index=0)
    lab("remove_nic", vm="shop", index=1)
    vmx = settings(lab, "web")
    assert vmx["ethernet0.networkName"] == "Management Network"
    assert "ethernet1.present" not in vmx
    lab("set_iso", vm="shop", iso="[datastore1] iso/debian.iso")
    assert "inserted in a VM" in lab.refused("delete_iso", path="[datastore1] iso/debian.iso")
    lab("set_iso", vm="shop")
    lab("delete_iso", path="[datastore1] iso/debian.iso", confirm="debian.iso")
    lab("set_autostart", vm="shop", enable=True)


def test_values_cannot_break_out_of_the_settings_file(lab: Lab) -> None:
    lab.vm()
    lab("reconfigure_vm", vm="web", options={"annotation": 'x"\nscsi0:1.fileName = "/bad.vmdk'})
    vmx = settings(lab, "web")
    assert list(vmx.disks()) == ["scsi0:0"]
    assert vmx["annotation"].startswith('x"\n')


def test_inventory(lab: Lab) -> None:
    lab.vm()
    assert lab("unregister_vm", vm="web")["files_kept_at"] == "[datastore1] web/web.vmx"
    assert lab("register_vm", path="[datastore1] web/web.vmx")["vm"] == "web"
    assert "already in the inventory" in lab.refused("register_vm", path="[datastore1] web/web.vmx")


def test_disks_outside_the_folder_are_not_deleted_with_the_vm(lab: Lab) -> None:
    lab.vm("other")
    lab.vm()
    path = lab.store("web/web.vmx")
    path.write_text(
        path.read_text()
        + 'scsi0:1.present = "TRUE"\n'
        + 'scsi0:1.fileName = "/vmfs/volumes/datastore1/other/other.vmdk"\n'
    )
    assert "outside its own folder" in lab.refused("delete_vm", vm="web", confirm="web")


def test_disk_formats(lab: Lab) -> None:
    lab.vm(disk_gb=10)
    assert lab("add_disk", vm="web", size_gb=5, disk_format="eager")["device"] == "scsi0:1"
    report = lab("disk_report")
    assert [(d["format"], d["size_gb"]) for d in report["disks"]] == [("thin", 10), ("thick", 5)]
    assert report["datastores"][0]["promised_gb"] == 15

    assert "already thin" in lab.refused(
        "convert_disk", vm="web", device="scsi0:0", disk_format="thin"
    )
    done = lab("convert_disk", vm="web", device="scsi0:0", disk_format="thick")
    assert done["state"] == "finished"
    assert not lab.store("web/web.vmdk").exists()
    assert {d["format"] for d in lab("disk_report", vm="web")["disks"]} == {"thick"}
    lab("convert_disk", vm="web", device="scsi0:1", disk_format="thin")
    assert lab("reclaim_disk", vm="web", device="scsi0:1")["state"] == "finished"

    assert "only grow" in lab.refused("grow_disk", vm="web", device="scsi0:0", size_gb=5)
    lab("grow_disk", vm="web", device="scsi0:0", size_gb=20)
    assert lab("vm_info", vm="web")["disks"][0]["size_gb"] == 20
    kept = lab("remove_disk", vm="web", device="scsi0:1")["file"]
    assert lab.store(f"web/{kept}").exists()
    assert "confirm='web'" in lab.refused(
        "remove_disk", vm="web", device="scsi0:0", delete_file=True
    )


def test_failed_conversion_keeps_the_original(lab: Lab) -> None:
    lab.vm()
    lab.set(fail="vmkfstools")
    lab.refused("convert_disk", vm="web", device="scsi0:0", disk_format="thick")
    lab.set(fail="")
    assert lab("vm_info", vm="web")["disks"][0]["file"] == "web.vmdk"
    assert lab.store("web/web.vmdk").exists()
