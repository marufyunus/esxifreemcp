# esxifreemcp

[![CI](https://github.com/marufyunus/esxifreemcp/actions/workflows/ci.yml/badge.svg)](https://github.com/marufyunus/esxifreemcp/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue)](LICENSE)

Let an AI assistant run your free ESXi server. esxifreemcp is an
[MCP](https://modelcontextprotocol.io) server that deploys and manages VMs, disks, networks and the
host itself, over nothing but SSH.

It serves one or many ESXi servers, over stdio for a client on the same computer, or over HTTP and
HTTPS with bearer tokens. It works with GitHub Copilot, Claude Code, OpenCode and other MCP clients.

The free edition of ESXi has no vCenter, and its API does not accept changes. The commands on the
host itself, `vim-cmd`, `esxcli` and `vmkfstools`, do everything. esxifreemcp turns them into 60
well-described tools, with checks around the dangerous ones.

![Deploying a VM from a template through esxifreemcp](docs/demo.svg)

## What you can ask for

- *"Deploy three web servers from the ubuntu-template VM, 2 CPUs and 4 GB each, with my SSH key."*
- *"Install the appliance in firewall.ova. Put its LAN side on VLAN 20."*
- *"Create a vSwitch on vmnic1 with jumbo frames, and port groups for VLANs 20, 30 and 40."*
- *"Which thin disks could outgrow the datastore? Convert the database disk to thick."*
- *"Compare free memory and disk space on all my ESXi servers."*
- *"Snapshot every VM, then shut them down in order and put the host in maintenance mode."*

| Area | What it covers |
|---|---|
| **Deploying** | New VMs from an ISO, clones of a template with cloud-init, OVA and OVF packages |
| **VMs** | Power, CPU, memory, network cards, ISO images, autostart, any `.vmx` option, removal |
| **Disks** | Thin and thick provisioning, conversion, growth, space reclaim, overcommit report |
| **Snapshots** | Create, list as a tree, revert, delete |
| **Networking** | vSwitches, uplinks, failover, port groups, VLANs, security policy, VMkernel interfaces |
| **Host** | Datastores, NFS, DNS, NTP, firewall, logs, maintenance mode, restart, any `esxcli` command |

The [tool reference](docs/tools.md) lists them all.

## Quick start

You need Python 3.11 or newer and the OpenSSH client on your computer, and SSH turned on in ESXi
(*Host > Actions > Services > Enable Secure Shell*).

**1. Install**

```console
pipx install git+https://github.com/marufyunus/esxifreemcp
```

**2. Give it a key**, and connect once by hand to check the host's fingerprint:

```console
ssh-keygen -t rsa -b 4096 -f ~/.ssh/esxi_rsa
cat ~/.ssh/esxi_rsa.pub | ssh root@192.0.2.10 'cat >> /etc/ssh/keys-root/authorized_keys'
```

**3. List your servers.** `esxifreemcp init` writes an example of `servers.json` and says where it is:

```json
{
  "esxi1": {
    "ip": "192.0.2.10",
    "username": "root",
    "auth": {
      "type": "ssh_key",
      "private_key_path": "~/.ssh/esxi_rsa"
    }
  },
  "esxi2": {
    "ip": "192.0.2.11",
    "username": "root",
    "auth": {
      "type": "keyboard_interactive",
      "password_env": "ESXI2_PASSWORD"
    }
  }
}
```

Servers can log in with a key, a password or keyboard-interactive authentication. Then run
`esxifreemcp check`, which connects to each of them.

**4. Connect your client.** On the same computer, let the client start esxifreemcp:

```console
claude mcp add esxi -- esxifreemcp      # Claude Code
copilot mcp add esxi -- esxifreemcp     # GitHub Copilot CLI
opencode mcp add esxi -- esxifreemcp    # OpenCode
```

[Setup](docs/setup.md) covers every setting, access levels and problems.

## Over HTTP or HTTPS

Run it once, and connect from anywhere with a token:

```console
esxifreemcp token generate laptop
esxifreemcp serve -f servers.json --transport http --host 0.0.0.0 \
  --tls-cert server.crt --tls-key server.key
```

```console
claude mcp add --transport http esxi https://mcp.example.com:30031/mcp \
  --header "Authorization: Bearer $ESXI_MCP_TOKEN"
```

Each token has a name, an access level and, if you like, an expiry date. See
[connecting clients](docs/clients.md) for GitHub Copilot in VS Code, Copilot CLI, Claude Code and
OpenCode, and [HTTP, HTTPS and tokens](docs/http.md) for certificates, proxies and running it as a
service.

## Deploying VMs

**From a template.** Prepare one VM with cloud-init and VMware Tools, shut it down, and clone it as
often as you like. Each copy gets its own identity, MAC address, hostname, users and network.

**From an OVA or OVF.** Put the package in `~/esxi-images` on the computer that runs esxifreemcp.
The checksum is verified, disks are sent as a stream without unpacking them locally first, and the
settings that an appliance asks for can be filled in. No ovftool is needed.

**From an ISO.** Upload the image, create an empty VM and start the installer.

[Deploying](docs/deploying.md) shows each way in detail.

## Working on many things at once

- `query_hosts` asks all your ESXi servers the same question at once.
- `query_many` asks many questions side by side, and `change_many` makes many changes side by side.
- Work on different VMs runs in parallel. Work on the same VM waits its turn, so that two changes
  cannot overwrite each other. A clone or upload never blocks quick questions.
- Clones, uploads and conversions run as jobs that report their progress.
- All commands share one SSH connection, and identical questions share one answer.

[How it works](docs/how-it-works.md) has the details.

## Finding the right tool

`find_tools` searches the tools by what you want to do. Set `tools = "search"` in the configuration
to show the model only 9 tools. It finds the other 51 when it needs them, which saves context.

## Safety

This gives a language model root access to a server, so it is careful where mistakes are expensive:

- **Asks first.** Deleting, reverting and restarting the host refuse until they are called again
  with the name of what they affect, and tell the model to ask you before that.
- **Never saws off the branch it sits on.** The switch, port group and interface that carry the SSH
  connection cannot be removed or cut off by the network tools.
- **Cleans up after itself.** If a deployment fails halfway, exactly the files it made are removed.
  An existing folder is never reused.
- **Access levels.** Choose `full`, `operate` or `read` per host and per token, and list `protected_vms` that must
  never be changed.
- **Strict about input.** Names and paths are checked and quoted, SSH host keys are always verified,
  and local files can only be read from the folders you list.
- **Keeps secrets.** Tokens are stored as hashes. Passwords never reach the model, a log or a
  command line, and a refused password is not repeated, so that ESXi does not lock the account.
- **Keeps a record.** Every change can be written to an audit log, with the token that made it.

The confirmation is a request to the model, not a lock. Keep your MCP client's own approval turned on
for tools that change things, keep backups, and use `access = "operate"` or `"read"` on hosts where
that is all you need. Broadcom offers no support for managing the free edition this way.

## Limits

- VMs with encryption, a virtual TPM, raw device mappings or snapshots cannot be cloned.
- OVA packages with a single VM. Appliances that read their settings only from a CD are deployed
  without them.
- CPU, memory, disk and network card changes need the VM to be off.
- At most 8 virtual CPUs per VM, as in the free edition. Raise `max_vcpus` with a paid license.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Report security problems as described in
[SECURITY.md](SECURITY.md).

## License

Apache 2.0, see [LICENSE](LICENSE). Not affiliated with VMware or Broadcom. ESXi is their trademark.
