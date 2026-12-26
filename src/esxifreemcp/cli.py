"""Command line entry point. Without a command it serves MCP over standard input and output."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from esxifreemcp import __version__, config
from esxifreemcp.errors import EsxiError
from esxifreemcp.host import Host
from esxifreemcp.server import build
from esxifreemcp.ssh import Ssh


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="esxifreemcp", description="MCP server that manages free ESXi hosts over SSH."
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("-c", "--config", type=Path, help=f"default: {config.default_path()}")
    sub = parser.add_subparsers(dest="command")
    for name, text in (
        ("serve", "Serve MCP over standard input and output. This is the default."),
        ("init", "Write an example configuration file."),
        ("check", "Connect to every configured host and report what is found."),
    ):
        sub.add_parser(name, help=text, description=text)
    return parser


def _init(path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as handle:
        handle.write(config.EXAMPLE)
    print(f"wrote {path}, now edit the address in it")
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


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "init":
            return _init(args.config or config.default_path())
        settings = config.load(args.config)
        if args.command == "check":
            return _check(settings)
        build(settings).run("stdio")
        return 0
    except FileExistsError as exc:
        print(f"error: {exc.filename} already exists", file=sys.stderr)
        return 2
    except EsxiError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
