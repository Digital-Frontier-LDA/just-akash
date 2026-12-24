"""SSH transport: exec and connect only.

The lease carries no trusted ssh host key, so the host that answers cannot be verified
(just-akash-xit). exec never sends input. connect sends what you type in a terminal, to a
host whose key can't be verified; without a terminal on stdin it refuses.
"""

import fcntl
import os
import select
import stat
import subprocess
import sys
import termios
from typing import Any

from just_akash.api import _build_ssh_cmd, _extract_ssh_info, _find_ssh_key

from .base import Transport, TransportConfig

SSH_INJECT_REFUSED = (
    "the ssh host key cannot be verified, so secrets are not sent over ssh. Use the "
    "lease-shell transport (the default). While lease-shell is unavailable, inject does not "
    "work: a refused secret is better than a leaked one. Check 'just-akash status' and retry."
)
SSH_INPUT_REFUSED = (
    "the ssh host key cannot be verified, so input is not sent over ssh. Use lease-shell "
    "(for secrets, use 'just-akash inject'). If lease-shell is unavailable, check "
    "'just-akash status' and retry."
)
SSH_CONNECT_REFUSED = (
    "connect over ssh needs a terminal on stdin: the ssh host key cannot be verified, so "
    "piped or redirected input is not sent. Use lease-shell ('just-akash exec' for commands, "
    "'just-akash inject' for secrets). If lease-shell is unavailable, check "
    "'just-akash status' and retry."
)

# The other end is closed, or (POLLRDHUP, Linux only) a socket's peer stopped writing.
_NO_MORE_INPUT = select.POLLHUP | getattr(select, "POLLRDHUP", 0)


def refuse_ssh_input() -> None:
    """Raise if input is waiting on file descriptor 0; never block.

    It reads nothing and never changes the file-status flags: the open pipe may be shared with
    other processes, and so are its flags (just-akash-pbvx).

    Call it before starting ssh with ``stdin=DEVNULL``: dropping the input silently would
    let a remote ``cat > file`` empty the file and report success.
    """
    try:
        mode = os.fstat(0).st_mode
    except OSError:
        return  # stdin is closed: there is no input
    if stat.S_ISREG(mode):
        raise RuntimeError(SSH_INPUT_REFUSED)
    if not (stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode)):
        return
    waiting, ended = 0, False
    try:
        readable, _, _ = select.select([0], [], [], 0)
        if readable:
            # No bytes waiting means end of input, or that another reader took them: only a
            # hang-up tells which. Look for it before counting, so that a writer that writes
            # and closes in between is not taken for one that wrote nothing.
            poller = select.poll()
            poller.register(0, _NO_MORE_INPUT)
            ended = any(event & _NO_MORE_INPUT for _, event in poller.poll(0))
            count = fcntl.ioctl(0, termios.FIONREAD, bytes(4))
            waiting = int.from_bytes(count, sys.byteorder)
    except OSError:
        ended = False  # it can't be inspected, so input may be lost
    if waiting:
        raise RuntimeError(SSH_INPUT_REFUSED)
    if not ended:
        # Open but idle, which is common in CI, or unreadable: input may still come, so say so.
        print("Warning: piped input is not sent over ssh.", file=sys.stderr)


def require_ssh_terminal() -> None:
    """Raise unless file descriptor 0 is a terminal. Call it before connect starts ssh."""
    if not os.isatty(0):  # also False when stdin is closed
        raise RuntimeError(SSH_CONNECT_REFUSED)


def warn_ssh_host_unverified() -> None:
    print(
        "Warning: the ssh host key is not verified. Do not type a password or any other secret.",
        file=sys.stderr,
    )


class SSHTransport(Transport):
    """
    SSH-based shell transport.

    Wraps the SSH subprocess helpers from just_akash.api.
    """

    def __init__(self, config: TransportConfig) -> None:
        self._config = config
        self._ssh_info: dict[str, Any] | None = None
        self._key_path: str | None = None

    def prepare(self) -> None:
        """Extract SSH info from deployment and locate SSH key."""
        self._ssh_info = _extract_ssh_info(self._config.deployment)
        if not self._ssh_info:
            from just_akash.cli import NO_SSH_MSG

            raise RuntimeError(NO_SSH_MSG)
        self._key_path = _find_ssh_key(self._config.ssh_key_path or "")
        if not self._key_path:
            raise RuntimeError("No SSH key found. Specify with --key")

    def exec(self, command: str) -> int:
        """Run command via SSH subprocess; return exit code. Input is refused, not sent."""
        assert self._ssh_info is not None, "Call prepare() first"  # noqa: S101 type-narrowing
        assert self._key_path is not None, "Call prepare() first"  # noqa: S101 type-narrowing
        ssh_cmd = _build_ssh_cmd(self._ssh_info, self._key_path)
        ssh_cmd.append(command)
        refuse_ssh_input()
        result = subprocess.run(ssh_cmd, text=True, stdin=subprocess.DEVNULL)
        return result.returncode

    def inject(self, remote_path: str, content: str) -> None:
        """Always refuse: the host key cannot be verified, so no secret is sent over ssh."""
        raise RuntimeError(SSH_INJECT_REFUSED)

    def connect(self) -> None:
        """Interactive SSH shell (replaces process via os.execvp — never returns).

        Refuses unless stdin is a terminal.
        """
        assert self._ssh_info is not None, "Call prepare() first"  # noqa: S101 type-narrowing
        assert self._key_path is not None, "Call prepare() first"  # noqa: S101 type-narrowing
        ssh_cmd = _build_ssh_cmd(self._ssh_info, self._key_path)
        require_ssh_terminal()
        warn_ssh_host_unverified()
        os.execvp("ssh", ssh_cmd)

    def validate(self) -> bool:
        """Return True if deployment has SSH port 22 configured."""
        return _extract_ssh_info(self._config.deployment) is not None
