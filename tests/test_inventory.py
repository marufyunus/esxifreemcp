from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

import pytest

import fake_esxi
from conftest import Lab
from esxifreemcp import config
from esxifreemcp.config import HostConfig
from esxifreemcp.errors import EsxiError
from esxifreemcp.server import build
from esxifreemcp.ssh import Ssh


def write(folder: Path, hosts: object) -> Path:
    file = folder / "servers.json"
    file.write_text(json.dumps(hosts))
    file.chmod(0o600)
    return file


def test_inventory(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LAB_PW", "from-env")
    file = write(tmp_path, {
        "a": {"ip": "192.0.2.1", "username": "admin", "port": 2222,
              "auth": {"type": "password", "password": "in-file"}},
        "b": {"address": "192.0.2.2", "auth": {"type": "keyboard_interactive",
                                               "password_env": "LAB_PW"}},
        "c": {"ip": "192.0.2.3", "auth": {"type": "ssh_key", "private_key_path": "/k"},
              "access": "read"},
    })  # fmt: skip
    hosts = config.load(None, file).hosts
    a, b, c = hosts["a"], hosts["b"], hosts["c"]
    assert (a.address, a.user, a.port, a.auth, a.password) == (
        "192.0.2.1", "admin", 2222, "password", "in-file",
    )  # fmt: skip
    assert (b.user, b.auth, b.password) == ("root", "keyboard_interactive", "from-env")
    assert (c.auth, c.identity_file, c.access) == ("ssh_key", "/k", "read")


@pytest.mark.parametrize(
    ("host", "text"),
    [
        ({"auth": {"type": "magic"}}, "auth type"),
        ({"auth": {"type": "password", "pass": "hidden"}}, "unknown pass"),
        ({"auth": {"type": "ssh_key", "password": "hidden"}}, "ssh-agent"),
        ({"auth": {"type": "password", "password": "hid\nden"}}, "line break"),
        ({"auth": {"type": "password", "password_env": "NOT_SET"}}, "NOT_SET is not set"),
        ({"address": "192.0.2.2"}, "either ip or address"),
        ({"auth": "hidden"}, "auth is not valid"),
    ],
)
def test_mistakes_are_explained_without_secrets(tmp_path: Path, host: dict, text: str) -> None:
    with pytest.raises(EsxiError) as caught:
        config.load(None, write(tmp_path, {"a": {"ip": "192.0.2.1", **host}}))
    assert text in str(caught.value)
    assert "hidden" not in str(caught.value)


def test_a_host_is_defined_once(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text('[hosts.a]\naddress = "192.0.2.1"\n')
    write(tmp_path, {"a": {"ip": "192.0.2.1"}})
    with pytest.raises(EsxiError, match="in both"):
        config.load(tmp_path / "config.toml")


@pytest.mark.skipif(os.name == "nt", reason="file modes")
def test_a_readable_file_with_passwords_is_reported(tmp_path: Path, capsys) -> None:
    auth = {"type": "password", "password": "x"}
    file = write(tmp_path, {"a": {"ip": "192.0.2.1", "auth": auth}})
    config.load(None, file)
    assert capsys.readouterr().err == ""
    file.chmod(0o644)
    config.load(None, file)
    assert "chmod 600" in capsys.readouterr().err


def test_passwords_can_be_typed(tmp_path: Path, monkeypatch) -> None:
    file = write(tmp_path, {"a": {"ip": "192.0.2.1", "auth": {"type": "keyboard_interactive"}}})
    loaded = config.load(None, file)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    with pytest.raises(EsxiError, match="password_env"):
        config.ask_passwords(loaded)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(config.getpass, "getpass", lambda prompt: "typed")
    assert config.ask_passwords(loaded).hosts["a"].password == "typed"


def test_a_wrong_password_is_not_repeated(tmp_path: Path) -> None:
    """The program that ssh asks gives the exact password, and a refusal ends the attempts."""
    script = tmp_path / "ssh.py"
    script.write_text(
        "import os, subprocess, sys\n"
        "said = subprocess.run([os.environ['SSH_ASKPASS'], 'Password:'], capture_output=True)\n"
        f"open({str(tmp_path / 'tries')!r}, 'a').write('x')\n"
        "if said.stdout.decode() == 'p$w \"`\\'%1\\n':\n    print('in'); sys.exit(0)\n"
        "print('Permission denied (keyboard-interactive).', file=sys.stderr); sys.exit(255)\n"
    )

    def connect(password: str) -> Ssh:
        host = HostConfig("a", "192.0.2.1", auth="password", password=password,
                          share_connection=False)  # fmt: skip
        return Ssh(host, (sys.executable, str(script)))

    assert connect("p$w \"`'%1").run("true") == "in\n"
    (tmp_path / "tries").unlink()
    wrong = connect("wrong")
    for _ in range(4):
        with pytest.raises(EsxiError, match="refused the password"):
            wrong.run("true")
    assert (tmp_path / "tries").read_text() == "x"


def test_asking_several_hosts(lab: Lab) -> None:
    lab.vm()
    command = [sys.executable, fake_esxi.__file__, str(lab.root)]
    base = {"share_connection": False}
    lab.config = config.parse({
        "hosts": {"one": {"ip": "192.0.2.10", **base}, "two": {"ip": "192.0.2.10", **base},
                  "gone": {"ip": "192.0.2.99", **base}},
        "server": {"ssh_command": command},
    })  # fmt: skip
    lab.server = build(lab.config)
    answers = lab("query_hosts", tool="list_vms")
    assert answers["one"][0]["name"] == answers["two"][0]["name"] == "web"
    assert "not trusted yet" in answers["gone"]["error"]
    assert list(lab("query_hosts", tool="host_info", hosts=["two"])) == ["two"]
    assert "not a read-only tool" in lab.refused("query_hosts", tool="delete_vm")
    assert "say which host" in lab.refused("list_vms")


@pytest.mark.skipif(
    not (os.environ.get("ESXI_TEST_SSH") and shutil.which("ssh")),
    reason="needs a login prepared by the CI workflow",
)
@pytest.mark.parametrize("share", [True, False])
@pytest.mark.parametrize("auth", ["password", "keyboard_interactive"])
def test_real_password_login(auth: str, share: bool) -> None:
    user, password, port, known = os.environ["ESXI_TEST_SSH"].split(",")
    command = ("ssh", "-F", "none", "-o", f"UserKnownHostsFile={known}")

    def connect(password: str) -> Ssh:
        host = HostConfig("a", "127.0.0.1", user=user, port=int(port), auth=auth,
                          password=password, share_connection=share)  # fmt: skip
        return Ssh(host, command)

    good = connect(password)
    assert good.run("echo hello") == "hello\n"
    assert good.run("cat", stdin="through\n") == "through\n"
    with pytest.raises(EsxiError, match="refused the password"):
        connect("wrong").run("true")
