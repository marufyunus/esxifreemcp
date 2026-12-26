# Connecting clients

There are two ways to connect:

- **HTTP or HTTPS.** esxifreemcp runs once, and any number of clients connect with a
  [bearer token](http.md). Use this for several people or computers.
- **stdio.** The client starts esxifreemcp itself, on the same computer. Nothing else is needed.

The HTTP examples use this address and keep the token in a variable, so that it stays out of files
that you may commit:

```console
export ESXI_MCP_TOKEN="esxi_..."
```

Replace `https://mcp.example.com:30031/mcp` with your own address. On the same computer that is
`http://127.0.0.1:30031/mcp`.

- [GitHub Copilot in VS Code](#github-copilot-in-vs-code)
- [GitHub Copilot CLI](#github-copilot-cli)
- [Claude Code](#claude-code)
- [OpenCode](#opencode)
- [Other clients](#other-clients)

## GitHub Copilot in VS Code

Put this in `.vscode/mcp.json`, or in your profile with the command *MCP: Open User Configuration*.
VS Code asks for the token once and stores it safely.

```json
{
  "inputs": [
    {
      "type": "promptString",
      "id": "esxi-token",
      "description": "Token for esxifreemcp",
      "password": true
    }
  ],
  "servers": {
    "esxi": {
      "type": "http",
      "url": "https://mcp.example.com:30031/mcp",
      "headers": {
        "Authorization": "Bearer ${input:esxi-token}"
      }
    }
  }
}
```

With stdio:

```json
{
  "servers": {
    "esxi": {
      "type": "stdio",
      "command": "esxifreemcp"
    }
  }
}
```

Choose *Agent* in the chat, and check the server under the tools button.

## GitHub Copilot CLI

```console
copilot mcp add --transport http \
  --header "Authorization: Bearer $ESXI_MCP_TOKEN" \
  esxi https://mcp.example.com:30031/mcp
```

This writes the token to `~/.copilot/mcp-config.json`, which then looks like this:

```json
{
  "mcpServers": {
    "esxi": {
      "type": "http",
      "url": "https://mcp.example.com:30031/mcp",
      "headers": {
        "Authorization": "Bearer esxi_..."
      },
      "tools": ["*"]
    }
  }
}
```

With stdio:

```console
copilot mcp add esxi -- esxifreemcp
```

Copilot CLI does not read `.vscode/mcp.json`.

## Claude Code

```console
claude mcp add --transport http esxi https://mcp.example.com:30031/mcp \
  --header "Authorization: Bearer $ESXI_MCP_TOKEN"
```

Add `--scope user` to have it in all your projects. To share it with a team, commit this `.mcp.json`.
Each person sets `ESXI_MCP_TOKEN` to a token of their own.

```json
{
  "mcpServers": {
    "esxi": {
      "type": "http",
      "url": "https://mcp.example.com:30031/mcp",
      "headers": {
        "Authorization": "Bearer ${ESXI_MCP_TOKEN}"
      }
    }
  }
}
```

With stdio:

```console
claude mcp add esxi -- esxifreemcp
```

`claude mcp list` shows whether the connection works.

## OpenCode

In `opencode.json`, in the project or in `~/.config/opencode/`:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "esxi": {
        "type": "remote",
        "url": "https://mcp.example.com:30031/mcp",
        "oauth": false,
        "headers": {
          "Authorization": "Bearer {env:ESXI_MCP_TOKEN}"
        }
      }
    }
  }
}
```

With stdio:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "esxi": {
        "type": "local",
        "command": ["esxifreemcp"]
      }
    }
  }
}
```

OpenCode 1 has no `servers` level. There, put `"esxi": { ... }` directly under `"mcp"`.
`opencode mcp list` shows whether the connection works.

## Other clients

Most take one of these two forms:

```json
{
  "mcpServers": {
    "esxi": {
      "type": "http",
      "url": "https://mcp.example.com:30031/mcp",
      "headers": {
        "Authorization": "Bearer esxi_..."
      }
    }
  }
}
```

```json
{
  "mcpServers": {
    "esxi": {
      "command": "esxifreemcp"
    }
  }
}
```

To try the connection without a client:

```console
curl -s https://mcp.example.com:30031/mcp \
  -H "Authorization: Bearer $ESXI_MCP_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "initialize",
  "params": {
    "protocolVersion": "2025-06-18",
    "capabilities": {},
    "clientInfo": {
      "name": "curl",
      "version": "1"
    }
  }
}'
```

A wrong or missing token gives status 401.

## If it does not connect

| What you see | What to do |
|---|---|
| 401 | The token is wrong, expired or revoked. See `esxifreemcp token list` |
| A certificate error | The client does not trust your certificate, see [HTTPS](http.md#https) |
| Connection refused | Start the server with `--host 0.0.0.0` if the client is on another computer |
| Command not found, with stdio | Give the full path, from `which esxifreemcp` or `where esxifreemcp` |
| Fewer tools than expected | The token or the host has a lower access level, or `tools = "search"` is set |
