from __future__ import annotations

import json
import os
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import anyio
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

import fake_esxi
from conftest import Lab
from esxifreemcp.cli import main
from esxifreemcp.errors import EsxiError
from esxifreemcp.tokens import Tokens


class Remote:
    """The server as its own process, reached over the network."""

    def __init__(self, lab: Lab, folder: Path) -> None:
        self.lab = lab
        self.config = folder / "config.toml"
        self.tokens = Tokens(folder / "tokens.json")
        self.config.write_text(
            '[hosts.lab]\naddress = "192.0.2.10"\n[server]\n'
            f"audit_log = '{lab.audit}'\n"
            f"ssh_command = ['{sys.executable}', '{fake_esxi.__file__}', '{lab.root}']\n"
            f"[http]\ntokens_file = '{self.tokens.path}'\n"
        )
        self.process: subprocess.Popen[bytes] | None = None
        self.verify: Any = True

    def start(self, *options: str, scheme: str = "http") -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.url = f"{scheme}://127.0.0.1:{port}/mcp"
        self.process = subprocess.Popen(
            [sys.executable, "-m", "esxifreemcp", "-c", str(self.config), "serve",
             "--transport", "streamable-http", "--port", str(port), *options],
            env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")},
        )  # fmt: skip
        for _ in range(100):
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", port)) == 0:
                    return
            time.sleep(0.1)
        raise AssertionError("the server did not start")

    def use(self, token: str, work: Any, mode: str = "auto", url: str = "") -> Any:
        async def go() -> Any:
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            async with httpx2.AsyncClient(headers=headers, verify=self.verify, timeout=60) as http:
                transport = streamable_http_client(url or self.url, http_client=http)
                async with Client(transport, mode=mode) as client:
                    return await work(client)

        return anyio.run(go)

    def names(self, token: str, **more: Any) -> set[str]:
        async def work(client: Client) -> set[str]:
            return {tool.name for tool in (await client.list_tools()).tools}

        return self.use(token, work, **more)

    def call(self, token: str, tool: str, **arguments: Any) -> tuple[bool, str]:
        async def work(client: Client) -> tuple[bool, str]:
            result = await client.call_tool(tool, arguments)
            return not result.is_error, "".join(c.text for c in result.content)

        return self.use(token, work)

    def post(self, **headers: str) -> httpx2.Response:
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        accept = {"Accept": "application/json, text/event-stream"}
        return httpx2.post(self.url, json=body, headers={**accept, **headers})


@pytest.fixture
def remote(lab: Lab, tmp_path: Path):
    made = Remote(lab, tmp_path)
    yield made
    if made.process:
        made.process.terminate()
        made.process.wait()


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_tokens_limit_what_can_be_done(remote: Remote, mode: str) -> None:
    admin = remote.tokens.generate("admin", "full", None)
    viewer = remote.tokens.generate("viewer", "read", None)
    remote.start()
    assert "create_vm" in remote.names(admin, mode=mode)
    seen = remote.names(viewer, mode=mode)
    assert "list_vms" in seen
    assert not {"create_vm", "power_vm", "change_many"} & seen

    vm = {"name": "web", "datastore": "datastore1", "network": "VM Network"}
    ok, text = remote.call(viewer, "create_vm", **vm)
    assert not ok
    assert "'viewer' only has read access" in text
    ok, text = remote.call(viewer, "change_many", calls=[{"tool": "create_vm", "arguments": vm}])
    assert "create_vm" in text
    assert "only has read access" in text
    assert remote.lab.state["vms"] == {}

    assert remote.call(admin, "create_vm", **vm)[0]
    assert remote.call(admin, "clone_vm", source="web", name="web2")[0]
    log = [json.loads(line) for line in remote.lab.audit.read_text().splitlines()]
    assert [(e["caller"], e["action"]) for e in log] == [
        ("admin", "create_vm"), ("admin", "clone_vm"),
    ]  # fmt: skip


def test_requests_without_a_valid_token(remote: Remote) -> None:
    token = remote.tokens.generate("admin", "full", None)
    remote.start()
    answer = remote.post()
    assert answer.status_code == 401
    assert answer.headers["www-authenticate"].startswith("Bearer")
    for value in ("Bearer wrong", f"Basic {token}", token, "Bearer", f"Bearer {token}x"):
        assert remote.post(Authorization=value).status_code == 401
    # Revoking works while the server runs, and so does a new token.
    assert "list_vms" in remote.names(token, url=remote.url + "/")
    other = remote.tokens.generate("other", "full", None)
    remote.tokens.revoke("admin")
    assert remote.post(Authorization=f"Bearer {token}").status_code == 401
    assert "list_vms" in remote.names(other)
    remote.tokens.path.write_text("broken")
    assert remote.post(Authorization=f"Bearer {other}").status_code == 503


def test_a_proxy_may_use_another_name(remote: Remote) -> None:
    token = remote.tokens.generate("admin", "full", None)
    remote.start()
    answer = remote.post(Authorization=f"Bearer {token}", Host="esxi.example.com")
    assert answer.status_code not in (401, 403, 421)


def test_without_tokens_only_locally(remote: Remote, capsys) -> None:
    base = ["-c", str(remote.config), "serve", "-t", "http"]
    assert main(base) == 2
    assert "token generate" in capsys.readouterr().err
    assert main([*base, "--allow-unauthenticated-http", "-H", "0.0.0.0"]) == 2
    remote.start("--allow-unauthenticated-http")
    assert "create_vm" in remote.names("")
    assert remote.post(Host="evil.example.com").status_code == 421


@pytest.mark.skipif(not shutil.which("openssl"), reason="needs openssl")
def test_https(remote: Remote, tmp_path: Path, capsys) -> None:
    cert, key = tmp_path / "server.crt", tmp_path / "server.key"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-keyout",
         str(key), "-out", str(cert), "-subj", "/CN=lab", "-addext", "subjectAltName=IP:127.0.0.1"],
        check=True, capture_output=True,
    )  # fmt: skip
    token = remote.tokens.generate("admin", "full", None)
    assert main(["-c", str(remote.config), "serve", "-t", "http", "--tls-cert", str(cert)]) == 2
    assert "both a certificate and its key" in capsys.readouterr().err
    remote.start("--tls-cert", str(cert), "--tls-key", str(key), scheme="https")
    remote.verify = ssl.create_default_context(cafile=str(cert))
    assert remote.call(token, "host_info")[0]


def test_token_file(tmp_path: Path) -> None:
    tokens = Tokens(tmp_path / "sub" / "tokens.json")
    token = tokens.generate("ci", "operate", 1)
    text = tokens.path.read_text()
    assert token not in text
    if os.name != "nt":
        assert stat.S_IMODE(tokens.path.stat().st_mode) == 0o600
    who = tokens.check(token)
    assert who is not None
    assert (who.name, who.access) == ("ci", "operate")
    for bad in ("ci", "../x", ""):
        with pytest.raises(EsxiError):
            tokens.generate(bad, "full", None)
    data = json.loads(text)
    data["ci"]["expires"] = 1
    tokens.path.write_text(json.dumps(data))
    assert tokens.check(token) is None


def test_token_commands(remote: Remote, capsys) -> None:
    base = ["-c", str(remote.config), "token"]
    assert main([*base, "generate", "laptop", "--access", "read", "--days", "30"]) == 0
    token = capsys.readouterr().out.strip()
    assert remote.tokens.check(token) is not None
    assert main([*base, "list"]) == 0
    out = capsys.readouterr().out
    assert "laptop" in out
    assert "expires 20" in out
    assert token not in out
    assert main([*base, "revoke", "laptop"]) == 0
    assert remote.tokens.check(token) is None
