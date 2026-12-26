"""Serve MCP over HTTP or HTTPS, for clients on other computers or several at once."""

from __future__ import annotations

import ipaddress
import json
import sys

import uvicorn
from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import ASGIApp, Receive, Scope, Send

from esxifreemcp.caller import caller
from esxifreemcp.config import HttpConfig
from esxifreemcp.errors import EsxiError
from esxifreemcp.server import Server
from esxifreemcp.tokens import Tokens

PATH = "/mcp"


class Gate:
    """Lets requests with a valid bearer token through, and remembers whose it is."""

    def __init__(self, app: ASGIApp, tokens: Tokens | None) -> None:
        self.app = app
        self.tokens = tokens

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)  # startup and shutdown
            return
        if scope["path"] == PATH + "/":
            scope = {**scope, "path": PATH, "raw_path": PATH.encode()}
        if self.tokens is None:
            await self.app(scope, receive, send)
            return
        headers = [value for name, value in scope["headers"] if name == b"authorization"]
        scheme, _, token = headers[0].decode("latin-1").partition(" ") if headers else ("", "", "")
        try:
            who = self.tokens.check(token.strip()) if scheme.lower() == "bearer" else None
        except EsxiError as exc:
            print(f"error: {exc}", file=sys.stderr)
            await _refuse(send, 503, "the server cannot read its tokens")
            return
        if who is None:
            await _refuse(send, 401, "a valid bearer token is required")
            return
        mark = caller.set(who)
        try:
            await self.app(scope, receive, send)
        finally:
            caller.reset(mark)


async def _refuse(send: Send, status: int, text: str) -> None:
    body = json.dumps({"error": text}).encode()
    headers = [(b"content-type", b"application/json"), (b"content-length", b"%d" % len(body))]
    if status == 401:
        headers.append((b"www-authenticate", b'Bearer realm="esxifreemcp"'))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def application(server: Server, tokens: Tokens | None) -> ASGIApp:
    # Stateless: every request stands alone, so clients survive a restart of this server, and
    # a request never runs with the access of whoever opened a session.
    security = None
    if tokens is not None:
        # A web page that tricks a browser into calling us has no token. The check of the Host
        # header is only needed without tokens, and would refuse names given by a proxy.
        security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    app = server.streamable_http_app(
        streamable_http_path=PATH,
        json_response=True,
        stateless_http=True,
        transport_security=security,
        host="127.0.0.1",
    )
    return Gate(app, tokens)


def serve(server: Server, http: HttpConfig, unauthenticated: bool) -> None:
    tokens = None if unauthenticated else Tokens(http.tokens_file)
    if unauthenticated and not is_loopback(http.host):
        raise EsxiError("without tokens, only this computer may connect. Use --host 127.0.0.1")
    if tokens and not tokens.load():
        raise EsxiError("there are no tokens yet, make one with: esxifreemcp token generate NAME")
    if bool(http.tls_cert) != bool(http.tls_key):
        raise EsxiError("HTTPS needs both a certificate and its key")
    for file in (http.tls_cert, http.tls_key):
        if file and not file.is_file():
            raise EsxiError(f"{file} does not exist")
    scheme = "https" if http.tls_cert else "http"
    if scheme == "http" and not is_loopback(http.host):
        print(
            "warning: tokens travel unencrypted over HTTP. Use HTTPS outside a trusted network",
            file=sys.stderr,
        )
    shown = f"[{http.host}]" if ":" in http.host else http.host
    print(f"serving MCP on {scheme}://{shown}:{http.port}{PATH}", file=sys.stderr)
    uvicorn.run(
        application(server, tokens),
        host=http.host,
        port=http.port,
        ssl_certfile=http.tls_cert,
        ssl_keyfile=http.tls_key,
        log_level="warning",
        access_log=False,
        server_header=False,
    )
