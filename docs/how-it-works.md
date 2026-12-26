# How it works

```mermaid
flowchart LR
    C[MCP client] -- stdio --> S[Tools]
    H[MCP clients] -- HTTPS --> T[Bearer tokens] --> S
    S --> R[Rules: access, protected VMs, confirmation]
    R --> L[Locks and shared answers]
    L --> O[OpenSSH client]
    O -- one connection --> E[vim-cmd, esxcli, vmkfstools]
```

## Talking to the host

esxifreemcp starts the `ssh` program of your computer. Your keys, agent, jump hosts and
`~/.ssh/config` therefore work as in a terminal. Nothing is installed on the host. For a password,
`ssh` calls a small helper, which reads it from the environment that only this `ssh` process has.

- `vim-cmd` handles VMs: inventory, power, snapshots.
- `esxcli` handles the host: networks, storage, maintenance.
- `vmkfstools` handles virtual disks.
- Settings of a VM are changed in its `.vmx` file while it is off. The previous file stays beside it
  as `.vmx.bak`, and the host is told to read the new one.

`vim-cmd` often reports a fault and still signals success, so its output is read as well, and
results are checked: a VM counts as deleted when it is gone from the inventory, not when the command
returned.

Every word that goes to the remote shell is quoted. Names of new things are limited to letters,
digits, dots, dashes and underscores, because `vim-cmd` splits its arguments a second time.

## Doing several things at once

**Locks.** Each change names what it touches. Conflicting changes wait up to 30 seconds and then say
what they are waiting for. Jobs wait as long as it takes.

| Change | Runs alone on | Shares |
|---|---|---|
| A change to a VM | that VM | the host |
| Creating, cloning, deploying | the new name | the host, and the source VM |
| Switches, port groups, DNS, firewall | the network settings | the host |
| Maintenance mode, host power | the whole host | |

So ten VMs can be cloned from one template side by side, and the host cannot be restarted meanwhile.

**Sessions.** At most `max_sessions` commands run on the host. Clones, uploads and conversions leave
one place free, so that a question gets its answer while they run.

**Shared answers.** The lists of VMs, datastores and networks are kept for three seconds, and equal
questions at the same moment are asked once. Every change discards them, including answers that were
still on their way. While a change runs, its own checks always go to the host.

**One connection.** The first command opens an SSH connection that the others reuse. It closes after
two idle minutes. The Windows version of OpenSSH cannot do this, so there each command connects
anew.

## Jobs

Clones, uploads, deployments and conversions run in the background. A tool waits 20 seconds and
returns the result if that was enough, or a job number for `job_status`. Jobs belong to the running
server. If your MCP client closes it, a transfer in progress stops, and an unfinished folder may be
left on the datastore.

## Over HTTP

Every request stands alone. There are no sessions, so clients do not notice a restart, and each
request has exactly the access of the token that came with it. Jobs keep the name and the access of
the token that started them. Locks are shared by all clients.

## Tool search

`find_tools` compares your words with the names, descriptions and arguments of all tools, and knows
some synonyms, such as OVA for OVF. It returns the best matches with their arguments. `query_many`
and `change_many` can call any of them, even those that are not in the client's list. Each call
follows the same rules as when it is made alone.

`query_many` refuses tools that change something. You can let your client approve it automatically
and still be asked for each `change_many`.

## Code

| File | Contents |
|---|---|
| `server.py` | The tools, search and batches |
| `host/` | What can be done on a host, one file per area |
| `ovf.py` | Reading OVA and OVF packages |
| `parsing.py` | Reading the output of ESXi's commands, and `.vmx` files |
| `locks.py`, `jobs.py` | Side-by-side work |
| `http.py`, `tokens.py`, `caller.py` | HTTP, bearer tokens and who is asking |
| `ssh.py`, `config.py`, `cli.py` | Connection, settings and inventory, command line |

The tests run against `tests/fake_esxi.py`, which imitates the commands of a host. After changing a
tool, run `python scripts/make_tool_reference.py`.
