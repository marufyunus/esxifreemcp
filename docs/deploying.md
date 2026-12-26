# Deploying VMs

The examples show what the model sends. You only have to ask in your own words.

## From a template

A template is an ordinary VM that is powered off and has no snapshots. To make one from Linux:

1. Install the system with `open-vm-tools` and `cloud-init`. Cloud images already have both.
2. Run `cloud-init clean --logs --machine-id` in it, and shut it down.

```json
{
  "source": "ubuntu-template",
  "name": "web1",
  "cpus": 2,
  "memory_mb": 4096,
  "network": "Servers",
  "hostname": "web1",
  "user_data": "#cloud-config\nusers:\n  - name: admin\n    sudo: ALL=(ALL) NOPASSWD:ALL\n    ssh_authorized_keys: [\"ssh-rsa AAAA...\"]\n",
  "network_config": {
    "version": 2,
    "ethernets": {
      "main": {
        "match": {
          "name": "e*"
        },
        "addresses": ["10.0.20.11/24"],
        "routes": [
          {
            "to": "default",
            "via": "10.0.20.1"
          }
        ],
        "nameservers": {
          "addresses": ["10.0.20.1"]
        }
      }
    }
  },
  "power_on": true
}
```

The settings travel in the VM's `guestinfo` variables, which cloud-init's VMware data source reads.
Anyone who can read the `.vmx` file can read them, so put public keys in them, not passwords.

`change_many` with several `clone_vm` calls deploys a whole group side by side.

## From an OVA or OVF package

Packages are read on the computer that runs esxifreemcp, from the folders in `file_dirs`.
`list_local_files` shows what is there.

1. `inspect_ovf` lists the hardware, networks, license and settings of the package.
2. `deploy_ovf` installs it:

```json
{
  "file": "firewall.ova",
  "name": "firewall",
  "datastore": "datastore1",
  "networks": {
    "WAN": "VM Network",
    "LAN": "Servers"
  },
  "properties": {
    "hostname": "fw1"
  },
  "disk_format": "thin",
  "power_on": true
}
```

`networks` can also be one port group for all of them. A package with a license is refused until
`accept_license` says that you agreed to it.

Disks are streamed to the datastore, converted there by `vmkfstools`, and checked against the
package's manifest on the way. While that runs, the datastore needs room for both the compressed and
the converted disk.

## From an installer ISO

```json
{
  "file": "debian.iso",
  "datastore": "datastore1"
}
```

```json
{
  "name": "db1",
  "datastore": "datastore1",
  "network": "Servers",
  "guest_os": "debian12-64",
  "iso": "[datastore1] iso/debian.iso",
  "disk_gb": 40,
  "power_on": true
}
```

The first call is `upload_iso`, the second `create_vm`. Finish the installation on the console, then
eject the image with `set_iso`.

Windows VMs get an LSI Logic SAS controller and an e1000e network card, for which the installer has
drivers. Other systems get the faster PVSCSI and VMXNET3.

## Thin and thick disks

Every tool that makes a disk takes `disk_format`:

| Format | ESXi's name | Behaviour |
|---|---|---|
| `thin` | thin | Takes space as it is written. The default |
| `thick` | zeroedthick | Reserves its full size, and zeroes each block before its first use |
| `eager` | eagerzeroedthick | Reserves and zeroes everything in advance. Slow to make, steady to use |

Thin disks can promise more than the datastore holds, and VMs stop when it runs full. `disk_report`
shows the size and the really used space of each disk, and how much each datastore has promised.

- `convert_disk` changes the format by making a copy, so it needs room for one.
- `reclaim_disk` gives zeroed blocks of a thin disk back. In the guest, zero the free space first.
- `reclaim_datastore` tells the storage below a VMFS datastore which blocks are free.
