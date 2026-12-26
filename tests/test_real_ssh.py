"""The same tools over a real OpenSSH client and server, with keys and a shared connection."""

from __future__ import annotations

import getpass
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

import fake_esxi
from conftest import Lab

SSHD = shutil.which("sshd") or shutil.which("sshd", path="/usr/sbin:/usr/local/sbin")

pytestmark = pytest.mark.skipif(
    not (SSHD and shutil.which("ssh") and shutil.which("ssh-keygen")),
    reason="needs the OpenSSH client and server",
)


@pytest.fixture
def real(lab: Lab, tmp_path: Path):
    folder = tmp_path / "ssh"
    folder.mkdir(mode=0o700)
    for name in ("host", "user"):
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ecdsa", "-N", "", "-f", str(folder / name)], check=True
        )
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    (folder / "remote.sh").write_text(
        f'exec {sys.executable} {fake_esxi.__file__} {lab.root} -- x "$SSH_ORIGINAL_COMMAND"\n'
    )
    (folder / "sshd_config").write_text(
        f"Port {port}\nListenAddress 127.0.0.1\nHostKey {folder}/host\nPidFile none\n"
        f"AuthorizedKeysFile {folder}/user.pub\nStrictModes no\nUsePAM no\n"
        f"PasswordAuthentication no\nForceCommand sh {folder}/remote.sh\n"
    )
    public = (folder / "host.pub").read_text().split()
    (folder / "known").write_text(f"[127.0.0.1]:{port} {public[0]} {public[1]}\n")
    (folder / "config").write_text(
        f"UserKnownHostsFile {folder}/known\nGlobalKnownHostsFile none\n"
    )
    server = subprocess.Popen(
        [str(SSHD), "-D", "-e", "-f", str(folder / "sshd_config")],
        stderr=(folder / "log").open("w"),
    )
    for _ in range(50):
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                break
        time.sleep(0.1)
    lab.configure(
        {"ssh_command": ["ssh", "-F", str(folder / "config")]},
        address="127.0.0.1", port=port, user=getpass.getuser(),
        identity_file=str(folder / "user"), share_connection=True,
    )  # fmt: skip
    yield folder
    server.terminate()
    server.wait()


def test_everything_goes_over_one_connection(lab: Lab, real: Path, make_ova) -> None:
    make_ova()
    lab.vm("web")
    done = lab("deploy_ovf", file="app.ova", datastore="datastore1", networks="VM Network")
    assert done["state"] == "finished"
    asked = lab("query_many", calls=[{"tool": "vm_info", "arguments": {"vm": "web"}}] * 6)
    assert all(answer["ok"] for answer in asked)
    assert (real / "log").read_text().count("Accepted publickey") == 1


def test_an_unknown_host_key_is_refused(lab: Lab, real: Path) -> None:
    (real / "known").write_text("")
    assert "not trusted yet" in lab.refused("list_vms")
