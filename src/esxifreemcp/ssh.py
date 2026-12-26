"""Run commands on an ESXi host through the system's own OpenSSH client.

Using the real client means that keys, agents, jump hosts and ~/.ssh/config work
as they do in a terminal. Host keys are always checked.
"""

from __future__ import annotations

import atexit
import contextlib
import os
import shlex
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Iterable, Iterator

from esxifreemcp.config import HostConfig
from esxifreemcp.errors import EsxiError, HostTimeout


def quote(*words: object) -> str:
    """Build one shell command from separate words, each safely quoted."""
    return " ".join(shlex.quote(str(word)) for word in words)


class _Master:
    """One connection that later commands reuse, so that they skip the slow handshake."""

    def __init__(self) -> None:
        self._folder = ""
        self._lock = threading.Lock()

    def options(self, base: list[str], who: list[str]) -> list[str]:
        with self._lock:
            if not self._folder:
                self._folder = tempfile.mkdtemp(prefix="esxi")
                atexit.register(self._close, base, who)
            socket = f"{self._folder}/s"
            if not os.path.exists(socket):
                # It goes to the background, and ends by itself after two idle minutes.
                subprocess.run(
                    [*base, "-f", "-N", "-M", "-S", socket, "-o", "ControlPersist=120", *who],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=30,
                    check=False,
                )
        # If that failed, this connects directly, and reports the reason properly.
        return ["-S", socket, "-o", "ControlMaster=no"]

    def _close(self, base: list[str], who: list[str]) -> None:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            if os.path.exists(f"{self._folder}/s"):
                subprocess.run(
                    [*base, "-S", f"{self._folder}/s", "-O", "exit", *who],
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
        shutil.rmtree(self._folder, ignore_errors=True)


class Ssh:
    def __init__(self, host: HostConfig, command: Iterable[str] = ("ssh",)) -> None:
        self.host = host
        self._base = [
            *command,
            "-T",
            "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=yes",
            "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=4",
            "-p", str(host.port),
        ]  # fmt: skip
        if host.identity_file:
            self._base += ["-i", host.identity_file, "-o", "IdentitiesOnly=yes"]
        self._who = ["-l", host.user, "--", host.address]
        # At most this many commands at a time. The others wait here, not on the host.
        self._slots = threading.BoundedSemaphore(host.max_sessions)
        # Copies and uploads take hours, so one place always stays free for quick questions.
        self._long_slots = threading.BoundedSemaphore(max(1, host.max_sessions - 1))
        self._master = _Master() if host.share_connection and os.name != "nt" else None

    @contextlib.contextmanager
    def _slot(self, timeout: float) -> Iterator[None]:
        with self._long_slots if timeout > 900 else contextlib.nullcontext(), self._slots:
            yield

    def _command(self) -> list[str]:
        """The ssh call up to the remote command, over the shared connection if there is one."""
        extra = self._master.options(self._base, self._who) if self._master else []
        return [*self._base, *extra, *self._who]

    def run(
        self,
        command: str,
        *,
        timeout: float = 60,
        stdin: str | None = None,
        check: bool = True,
    ) -> str:
        """Run a shell command and return its output.

        ``command`` goes to the remote shell as it is, so build it with ``quote``.
        """
        try:
            with self._slot(timeout):
                done = subprocess.run(
                    [*self._command(), command],
                    input=stdin.encode() if stdin is not None else b"",
                    capture_output=True,
                    timeout=timeout,
                    check=False,
                )
        except FileNotFoundError as exc:
            raise EsxiError("the ssh command was not found, install the OpenSSH client") from exc
        except subprocess.TimeoutExpired as exc:
            raise HostTimeout(
                f"no answer from {self.host.name} within {timeout:g} seconds"
            ) from exc
        out = done.stdout.decode(errors="replace")
        err = done.stderr.decode(errors="replace").strip()
        if done.returncode == 255:
            raise EsxiError(self._explain(err))
        if check and done.returncode:
            raise EsxiError(f"the host refused: {(err or out.strip() or 'no message')[-1500:]}")
        return out

    def send(self, target: str, chunks: Iterable[bytes], timeout: float) -> None:
        """Write chunks to a file on the host. ``target`` is already quoted."""
        failure: Exception | None = None
        with self._slot(timeout):
            process = subprocess.Popen(
                [*self._command(), f"cat > {target}"],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            timer = threading.Timer(timeout, process.kill)
            timer.start()
            try:
                assert process.stdin is not None
                for chunk in chunks:
                    process.stdin.write(chunk)
            except BrokenPipeError:
                pass  # the reason is in stderr
            except Exception as exc:
                failure = exc
                process.kill()
            finally:
                _, err = process.communicate()
                timer.cancel()
        if failure:
            raise failure
        text = err.decode(errors="replace").strip()
        if process.returncode == 255:
            raise EsxiError(self._explain(text))
        if process.returncode:
            raise EsxiError(f"the upload to {self.host.name} failed: {text or 'cut off'}")

    def _explain(self, err: str) -> str:
        who = f"{self.host.user}@{self.host.address}"
        if "Host key verification failed" in err or "host key is known" in err:
            return (
                f"the host key of {self.host.name} is not trusted yet. Connect once by hand with "
                f"'ssh -p {self.host.port} {who}' and check the fingerprint"
            )
        if "Permission denied" in err:
            return (
                f"{self.host.name} did not accept the SSH key. Add your public key to "
                f"/etc/ssh/keys-{self.host.user}/authorized_keys on the host"
            )
        if any(text in err for text in ("refused", "timed out", "No route")):
            return f"cannot connect to {self.host.name}. Is SSH turned on in the ESXi host? ({err})"
        return f"SSH to {self.host.name} failed: {err or 'no message'}"
