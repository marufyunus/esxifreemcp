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

## Your ESXi servers

They are listed in `servers.json`, next to the configuration. `esxifreemcp init` writes an example,
and `-f FILE` uses another file. Each server can log in its own way:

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
    },
    "access": "operate"
  },
  "esxi3": {
    "ip": "esxi3.example.com",
    "port": 2222,
    "username": "admin",
    "auth": {
      "type": "password",
      "password": "..."
    },
    "protected_vms": ["firewall"]
  }
}
```

The names are up to you. The model uses them to say which server it means, and `query_hosts` asks
all of them the same question at once.

### Logging in

| `type` | How it logs in |
|---|---|
| `ssh_key` | With a key, from `private_key_path`, `ssh-agent` or the usual files. The default |
| `keyboard_interactive` | With a password, the way ESXi asks for it unless it was set up otherwise |
| `password` | With a password, by either of the two methods that SSH has for it |

A password can come from three places:

- **`password_env`** names an environment variable that holds it. Best for services.
- **`password`** holds it in the file. Keep the file to yourself with `chmod 600 servers.json`.
- **Neither**, and it is asked for in the terminal when esxifreemcp starts. This works for
  `esxifreemcp serve --transport http` and `esxifreemcp check`. With stdio, nobody is there to type.

Keys are safer, because the password never leaves your computer. A passphrase on the key belongs in
`ssh-agent`. Passwords are given to `ssh` through its environment. They never appear in a command
line, a log, or anything the model sees.

ESXi locks an account after a few wrong passwords. So a password that was refused is not tried again
until esxifreemcp is restarted. Password logins need OpenSSH 8.4 or newer.

## Configuration

The file is `~/.config/esxifreemcp/config.toml`, or `%APPDATA%\esxifreemcp\config.toml` on Windows.
`esxifreemcp -c FILE` uses another one.

```toml
[server]
file_dirs = ["~/esxi-images"]
audit_log = "~/esxifreemcp-audit.jsonl"

[http]
host = "0.0.0.0"
tls_cert = "/etc/esxifreemcp/server.crt"
tls_key = "/etc/esxifreemcp/server.key"
```

The file can be missing if there is a `servers.json`.

### Settings of an ESXi server

These go into `servers.json`. A `[hosts.NAME]` section in the configuration takes the same ones.

| Setting | Default | Meaning |
|---|---|---|
| `ip` or `address` | required | Name or IP address. Aliases from `~/.ssh/config` work too |
| `username` or `user` | `root` | |
| `port` | `22` | |
| `auth` | `ssh_key` | See [logging in](#logging-in) |
| `access` | `full` | See below |
| `protected_vms` | none | Names of VMs that can be looked at but never changed |
| `max_vcpus` | `8` | The most CPUs that a VM may get |
| `max_sessions` | `4` | Commands that may run on the host at the same time |
| `share_connection` | `true` | Send all commands over one connection. Has no effect on Windows |

### Server settings

| Setting | Default | Meaning |
|---|---|---|
| `file_dirs` | `~/esxi-images` | Folders from which ISO, OVA and OVF files may be read |
| `tools` | `all` | `search` shows 9 tools, and the model finds the others with `find_tools` |
| `audit_log` | none | File that gets one JSON line for every change |
| `ssh_command` | `["ssh"]` | Another SSH client, or extra options for it |

### HTTP settings

See [HTTP, HTTPS and tokens](http.md).

### Access levels

| Level | Offers |
|---|---|
| `full` | Everything |
| `operate` | Looking, power, creating snapshots and answering questions of a VM |
| `read` | Looking only |

Over HTTP, each [token](http.md#tokens) has such a level too, and the lower one counts.

Tools that no host allows are not shown to the model at all. `protected_vms` applies to every tool
for VMs. `esxcli_run` takes any command, so the list cannot cover what that does.

### Without a file

One host can be set up with environment variables, which suits containers and MCP clients that keep
settings in one place: `ESXI_HOST`, `ESXI_USER`, `ESXI_PORT`, `ESXI_IDENTITY_FILE`, `ESXI_PASSWORD`,
`ESXI_ACCESS`,
`ESXI_FILE_DIRS` and `ESXI_TOOLS`.

```json
{
  "mcpServers": {
    "esxi": {
      "command": "esxifreemcp",
      "env": {
        "ESXI_HOST": "192.0.2.10",
        "ESXI_TOOLS": "search"
      }
    }
  }
}
```

## When it does not work

Start with `esxifreemcp check`. It connects to every host and says what is wrong.

| Message | What to do |
|---|---|
| *the host key is not trusted yet* | Connect once by hand, see above |
| *did not accept the SSH key* | Check `authorized_keys` on the host, and that `private_key_path` is the private key |
| *refused the password* | Correct it and restart esxifreemcp. ESXi unlocks a locked account after 15 minutes, unless set otherwise |
| *cannot connect* | Turn SSH on. ESXi turns it off at a restart unless its policy says otherwise |
| *busy: '…' is still running* | Another change to the same VM or host is not finished. See `job_status` |
| *ESXi asks a question* | `answer_question` replies to it. After copying files by hand, it is usually about "moved or copied" |
| The client does not connect | See [connecting clients](clients.md#if-it-does-not-connect) |
