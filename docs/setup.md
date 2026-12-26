# Setup

## On the ESXi host

1. In the host client, choose *Host > Actions > Services > Enable Secure Shell (SSH)*. To keep it on
   after a restart, open *Manage > Services*, select *TSM-SSH* and set its policy to start with the
   host.
2. Add your public key to `/etc/ssh/keys-root/authorized_keys`. RSA keys with 4096 bits work on
   every version. Hosts in FIPS mode refuse Ed25519 keys.
3. If you can, limit SSH in the firewall to the computer that runs esxifreemcp.

## On your computer

Install Python 3.11 or newer and the OpenSSH client, which Linux, macOS and Windows 10 and later
include or offer. Then:

```console
pipx install git+https://github.com/marufyunus/esxifreemcp
esxifreemcp init
```

Connect once by hand with `ssh -i ~/.ssh/esxi_rsa root@ADDRESS` and compare the fingerprint. An
unknown host key is refused, because the model cannot judge whether it is right.

esxifreemcp never asks for a password and has no setting for one. Protect the key with a passphrase
and let `ssh-agent` hold it.

## Configuration

The file is `~/.config/esxifreemcp/config.toml`, or `%APPDATA%\esxifreemcp\config.toml` on Windows.
`esxifreemcp -c FILE` uses another one.

```toml
[hosts.lab]
address = "192.0.2.10"
identity_file = "~/.ssh/esxi_rsa"
protected_vms = ["firewall"]

[hosts.office]
address = "esxi.example.com"
access = "operate"

[server]
file_dirs = ["~/esxi-images"]
audit_log = "~/esxifreemcp-audit.jsonl"
```

### Host settings

| Setting | Default | Meaning |
|---|---|---|
| `address` | required | Name or IP address. Aliases from `~/.ssh/config` work too |
| `user` | `root` | |
| `port` | `22` | |
| `identity_file` | | Private key. Without it, the agent and the usual files are tried |
| `access` | `full` | See below |
| `protected_vms` | none | Names of VMs that can be looked at but never changed |
| `max_vcpus` | `8` | The most CPUs that a VM may get |
| `max_sessions` | `4` | Commands that may run on the host at the same time |
| `share_connection` | `true` | Send all commands over one connection. Has no effect on Windows |

### Server settings

| Setting | Default | Meaning |
|---|---|---|
| `file_dirs` | `~/esxi-images` | Folders from which ISO, OVA and OVF files may be read |
| `tools` | `all` | `search` shows 8 tools, and the model finds the others with `find_tools` |
| `audit_log` | none | File that gets one JSON line for every change |
| `ssh_command` | `["ssh"]` | Another SSH client, or extra options for it |

### Access levels

| Level | Offers |
|---|---|
| `full` | Everything |
| `operate` | Looking, power, creating snapshots and answering questions of a VM |
| `read` | Looking only |

Tools that no host allows are not shown to the model at all. `protected_vms` applies to every tool
for VMs. `esxcli_run` takes any command, so the list cannot cover what that does.

### Without a file

One host can be set up with environment variables, which suits containers and MCP clients that keep
settings in one place: `ESXI_HOST`, `ESXI_USER`, `ESXI_PORT`, `ESXI_IDENTITY_FILE`, `ESXI_ACCESS`,
`ESXI_FILE_DIRS` and `ESXI_TOOLS`.

```json
{
  "mcpServers": {
    "esxi": {
      "command": "esxifreemcp",
      "env": { "ESXI_HOST": "192.0.2.10", "ESXI_TOOLS": "search" }
    }
  }
}
```

## When it does not work

Start with `esxifreemcp check`. It connects to every host and says what is wrong.

| Message | What to do |
|---|---|
| *the host key is not trusted yet* | Connect once by hand, see above |
| *did not accept the SSH key* | Check `authorized_keys` on the host, and that `identity_file` is the private key |
| *cannot connect* | Turn SSH on. ESXi turns it off at a restart unless its policy says otherwise |
| *busy: '…' is still running* | Another change to the same VM or host is not finished. See `job_status` |
| *ESXi asks a question* | `answer_question` replies to it. After copying files by hand, it is usually about "moved or copied" |
| The client does not see the server | Give the full path of the command, from `which esxifreemcp` or `where esxifreemcp` |
