# HTTP, HTTPS and tokens

```console
esxifreemcp token generate laptop
esxifreemcp serve -f servers.json --transport http
```

The first command shows a token, once. The second serves MCP at `http://127.0.0.1:30031/mcp`, using
the Streamable HTTP transport. [Connecting clients](clients.md) shows what to enter there.

## Tokens

```console
esxifreemcp token generate laptop
esxifreemcp token generate dashboard --access read
esxifreemcp token generate contractor --access operate --days 14
esxifreemcp token list
esxifreemcp token revoke contractor
```

- **Each token has its own access level**: `full`, `operate` or `read`. What counts is the lower of
  the token's level and the host's. Tools beyond it are neither shown nor run.
- **Make one token per person or program.** Its name appears as `caller` in the audit log, and it can
  be revoked without disturbing the others.
- **Changes take effect at once**, without a restart.
- Tokens are 256 random bits. The file `tokens.json` holds only their hashes, so a lost token cannot
  be shown again. Revoke it and make a new one.

The file is next to `config.toml`. `tokens_file` in the `[http]` section puts it elsewhere.

## HTTPS

Tokens give control of your servers and travel with every request. Outside a network that you trust,
use HTTPS:

```console
esxifreemcp serve -f servers.json --transport http --host 0.0.0.0 \
  --tls-cert server.crt --tls-key server.key
```

**With your own certificate authority**, or a public one, use the certificate with its full chain.

**For a lab**, make a certificate yourself, with the name and address that clients will use:

```console
openssl req -x509 -newkey rsa:3072 -nodes -days 365 \
  -keyout server.key -out server.crt -subj "/CN=mcp.example.com" \
  -addext "subjectAltName=DNS:mcp.example.com,IP:192.0.2.5"
```

Clients refuse it until they trust it. Add `server.crt` to the trusted certificates of their
operating system. Clients built on Node.js also accept `NODE_EXTRA_CA_CERTS=/path/to/server.crt`.

**Behind a reverse proxy**, leave esxifreemcp on `127.0.0.1` without a certificate. With Caddy, which
gets a public certificate by itself, this is the whole configuration:

```
mcp.example.com {
    reverse_proxy 127.0.0.1:30031
}
```

The proxy must pass the `Authorization` header on, which Caddy and nginx do. Let it wait at least 6
minutes for an answer, because a tool may wait for a VM to change its state.

## Options

| Option | In `[http]` | Default |
|---|---|---|
| `-t`, `--transport` | | `stdio`. `http` and `streamable-http` mean the same |
| `-H`, `--host` | `host` | `127.0.0.1`. `0.0.0.0` listens on all addresses |
| `-p`, `--port` | `port` | `30031` |
| `--tls-cert` | `tls_cert` | none |
| `--tls-key` | `tls_key` | none |
| | `tokens_file` | `tokens.json` next to `config.toml` |
| `--allow-unauthenticated-http` | | off. Needs no token, and only works on a loopback address |

## As a service

A unit for systemd, in `/etc/systemd/system/esxifreemcp.service`:

```ini
[Unit]
Description=MCP server for ESXi
After=network-online.target
Wants=network-online.target

[Service]
User=esxifreemcp
EnvironmentFile=-/etc/esxifreemcp/passwords.env
ExecStart=/usr/local/bin/esxifreemcp -c /etc/esxifreemcp/config.toml serve --transport http
Restart=on-failure
NoNewPrivileges=true
ProtectSystem=strict
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

The service account needs its own SSH key and `known_hosts` file. Create the tokens as that user:
`sudo -u esxifreemcp esxifreemcp -c /etc/esxifreemcp/config.toml token generate laptop`.

ISO, OVA and OVF files are read on the computer where esxifreemcp runs, not where the client is.
