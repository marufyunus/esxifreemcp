"""Command line entry point. Without a command it serves MCP over stdio."""

from __future__ import annotations

import argparse
import os
import sys
import time
from dataclasses import replace
from pathlib import Path

from esxifreemcp import __version__, config, http
from esxifreemcp.errors import EsxiError
from esxifreemcp.host import Host
from esxifreemcp.server import build
from esxifreemcp.ssh import Ssh
from esxifreemcp.tokens import Tokens


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="esxifreemcp", description="MCP server that manages free ESXi hosts over SSH."
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("-c", "--config", type=Path, help=f"default: {config.default_path()}")
    where = "JSON file with the ESXi servers, default: servers.json next to the configuration"
    parser.add_argument("-f", "--inventory", type=Path, help=where)
    sub = parser.add_subparsers(dest="command")
    text = "Serve MCP over standard input and output (the default) or over HTTP."
    serve = sub.add_parser("serve", help=text, description=text)
    serve.add_argument("-f", "--inventory", type=Path, default=argparse.SUPPRESS, help=where)
    serve.add_argument(
        "-t", "--transport", choices=("stdio", "http", "streamable-http"), default="stdio"
    )
    serve.add_argument("-H", "--host", help="address to listen on, default 127.0.0.1")
    serve.add_argument("-p", "--port", type=int, help="default 30031")
    serve.add_argument("--tls-cert", type=Path, metavar="FILE", help="certificate, for HTTPS")
    serve.add_argument("--tls-key", type=Path, metavar="FILE", help="its private key")
    serve.add_argument(
        "--allow-unauthenticated-http",
        action="store_true",
        help="ask for no token. Only possible on a loopback address",
    )
    for name, text in (
        ("init", "Write an example configuration and an example inventory."),
        ("check", "Connect to every configured host and report what is found."),
    ):
        command = sub.add_parser(name, help=text, description=text)
        if name == "check":
            command.add_argument(
                "-f", "--inventory", type=Path, default=argparse.SUPPRESS, help=where
            )
    text = "Manage the bearer tokens for HTTP."
    actions = sub.add_parser("token", help=text, description=text).add_subparsers(
        dest="action", required=True
    )
    generate = actions.add_parser("generate", help="Make a token and show it once.")
    generate.add_argument("name", help="who or what will use it")
    generate.add_argument("--access", choices=config.ACCESS, default="full")
    generate.add_argument("--days", type=int, help="let it expire after this many days")
    actions.add_parser("list", help="Show all tokens, without their values.")
    actions.add_parser("revoke", help="Remove a token. Takes effect at once.").add_argument("name")
    return parser


def _init(path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    servers = config.default_inventory(path)
    if servers.exists():
        raise FileExistsError(17, "exists", str(servers))
    with path.open("x", encoding="utf-8") as handle:
        handle.write(config.EXAMPLE)
    # Only the owner can read it, because it may get passwords.
    with os.fdopen(os.open(servers, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as handle:
        handle.write(config.INVENTORY)
    print(f"wrote {path}\nwrote {servers}, now put your ESXi servers in it")
    return 0


def _check(settings: config.Config) -> int:
    failed = 0
    for name, entry in settings.hosts.items():
        host = Host(entry, Ssh(entry, settings.ssh_command))
        try:
            info, vms = host.info(), host.list_vms()
            running = sum(vm["power"] == "on" for vm in vms)
            print(f"ok    {name}: {info['version']}, {len(vms)} VMs, {running} running, "
                  f"access {entry.access}")  # fmt: skip
        except EsxiError as exc:
            failed += 1
            print(f"FAIL  {name}: {exc}")
    return 1 if failed else 0


def _serve(settings: config.Config, args: argparse.Namespace) -> int:
    server = build(settings)
    if getattr(args, "transport", "stdio") == "stdio":
        server.run("stdio")
        return 0
    given = {key: getattr(args, key) for key in ("host", "port", "tls_cert", "tls_key")}
    changed = {key: value for key, value in given.items() if value is not None}
    http.serve(server, replace(settings.http, **changed), args.allow_unauthenticated_http)
    return 0


def _token(settings: config.HttpConfig, args: argparse.Namespace) -> int:
    tokens = Tokens(settings.tokens_file)
    if args.action == "generate":
        if args.days is not None and args.days < 1:
            raise EsxiError("--days must be at least 1")
        value = tokens.generate(args.name, args.access, args.days)
        print("This is the only time the token is shown:", file=sys.stderr)
        print(value)
    elif args.action == "revoke":
        tokens.revoke(args.name)
        print(f"revoked {args.name}")
    else:
        for name, entry in tokens.load().items():
            until = "never expires"
            if entry.get("expires"):
                until = "expires " + time.strftime("%Y-%m-%d", time.localtime(entry["expires"]))
            print(f"{name:<24} {entry['access']:<8} {until}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "init":
            return _init(args.config or config.default_path())
        if args.command == "token":
            return _token(config.load_http(args.config), args)
        settings = config.ask_passwords(config.load(args.config, args.inventory))
        if args.command == "check":
            return _check(settings)
        return _serve(settings, args)
    except FileExistsError as exc:
        print(f"error: {exc.filename} already exists", file=sys.stderr)
        return 2
    except EsxiError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
