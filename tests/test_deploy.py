from __future__ import annotations

from conftest import OVF, Lab, sparse_disk
from esxifreemcp.parsing import Vmx


def test_inspect_and_deploy(lab: Lab, make_ova) -> None:
    make_ova()
    seen = lab("inspect_ovf", file="app.ova")
    assert (seen["cpus"], seen["memory_mb"], seen["firmware"]) == (2, 4096, "efi")
    assert seen["guest_os"] == "other3xlinux-64"
    assert seen["networks"] == ["LAN"]
    assert [p["key"] for p in seen["properties"]] == ["hostname"]
    assert [d["size_gb"] for d in seen["disks"]] == [4, 1]

    done = lab(
        "deploy_ovf", file="app.ova", datastore="datastore1", networks={"LAN": "VM Network"},
        properties={"hostname": 'a"<b>'}, power_on=True,
    )  # fmt: skip
    assert done["result"]["power"] == "on"
    folder = lab.store("My-Appliance")
    vmx = Vmx.parse((folder / "My-Appliance.vmx").read_text())
    assert vmx.disks() == {"scsi0:0": "My-Appliance.vmdk", "scsi0:1": "My-Appliance_1.vmdk"}
    assert (vmx["scsi0.virtualDev"], vmx["virtualHW.version"]) == ("pvscsi", "13")
    assert "oe:value='a\"&lt;b&gt;'" in vmx["guestinfo.ovfEnv"]
    assert 'oe:key="build" oe:value="77"' in vmx["guestinfo.ovfEnv"]
    # Everything arrived, and the version ESXi insists on was put in.
    sent = (folder / "My-Appliance-flat.vmdk").read_bytes()
    assert sent == sparse_disk(version=3)
    assert not (folder / "import.vmdk").exists()


def test_plain_ovf_next_to_its_disk(lab: Lab) -> None:
    (lab.files / "app.ovf").write_text(OVF.replace("{license}", ""))
    (lab.files / "disk1.vmdk").write_bytes(sparse_disk())
    done = lab(
        "deploy_ovf", file="app.ovf", datastore="datastore1", networks="VM Network",
        name="app", disk_format="thick",
    )  # fmt: skip
    assert done["state"] == "finished"
    assert {d["format"] for d in lab("disk_report", vm="app")["disks"]} == {"thick"}


def test_damage_is_found_and_cleaned_up(lab: Lab, make_ova) -> None:
    make_ova(damage=True)
    text = lab.refused("deploy_ovf", file="app.ova", datastore="datastore1", networks="VM Network")
    assert "checksum does not match" in text
    assert [p.name for p in lab.store().iterdir()] == ["iso"]
    assert lab("list_vms") == []


def test_license_networks_and_properties_are_asked_for(lab: Lab, make_ova) -> None:
    make_ova(license="<EulaSection><Info/><License>Pay up</License></EulaSection>")
    base = {"file": "app.ova", "datastore": "datastore1", "networks": "VM Network"}
    assert "has a license" in lab.refused("deploy_ovf", **base)
    base["accept_license"] = True
    assert "LAN" in lab.refused("deploy_ovf", **{**base, "networks": {}})
    assert "unknown properties: x" in lab.refused("deploy_ovf", **base, properties={"x": "1"})


def test_only_listed_folders_can_be_read(lab: Lab, tmp_path, make_ova) -> None:
    secret = tmp_path / "secret.ova"
    secret.write_bytes(make_ova().read_bytes())
    (lab.files / "link.ova").symlink_to(secret)
    for name in ("../secret.ova", str(secret), "link.ova"):
        assert "no .ova" in lab.refused("inspect_ovf", file=name)


def test_hostile_packages(lab: Lab, make_ova) -> None:
    make_ova("a.ova", ovf='<!DOCTYPE x [<!ENTITY a "b">]>' + OVF)
    assert "entities" in lab.refused("inspect_ovf", file="a.ova")
    make_ova("b.ova", ovf=OVF.replace("disk1.vmdk", "../../etc/passwd"))
    assert "missing from the package" in lab.refused("inspect_ovf", file="b.ova")
    (lab.files / "c.ova").write_bytes(b"not a tar file")
    assert "cannot read c.ova" in lab.refused("inspect_ovf", file="c.ova")


def test_upload(lab: Lab) -> None:
    (lab.files / "new.iso").write_bytes(b"x" * 3_000_000)
    assert lab("list_local_files")[0]["file"].endswith("new.iso")
    done = lab("upload_iso", file="new.iso", datastore="datastore1")
    assert done["result"] == {"iso": "[datastore1] iso/new.iso"}
    assert lab.store("iso/new.iso").stat().st_size == 3_000_000
    assert "already exists" in lab.refused("upload_iso", file="new.iso", datastore="datastore1")
    names = [f["name"] for f in lab("browse_datastore", path="[datastore1] iso")]
    assert names == ["debian.iso", "new.iso"]
