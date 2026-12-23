"""SSH transport — exact v1.4 behavior wrapped in Transport interface."""

import os
import shlex
import subprocess
from typing import Any

from just_akash._confidential import withheld_scope
from just_akash.api import _build_ssh_cmd, _extract_ssh_info, _find_ssh_key

from .base import Transport, TransportConfig


class SSHTransport(Transport):
    """
    SSH-based shell transport.

    Wraps the SSH subprocess helpers from just_akash.api.
    Behavior is byte-for-byte identical to v1.4 CLI SSH commands.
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
        """Run command via SSH subprocess; return exit code."""
        assert self._ssh_info is not None, "Call prepare() first"  # noqa: S101 type-narrowing
        assert self._key_path is not None, "Call prepare() first"  # noqa: S101 type-narrowing
        ssh_cmd = _build_ssh_cmd(self._ssh_info, self._key_path)
        ssh_cmd.append(command)
        result = subprocess.run(ssh_cmd, text=True)
        return result.returncode

    def inject(self, remote_path: str, content: str) -> None:
        """Inject secrets via SSH — private before any secret byte (just-akash-lll).

        Mirrors ``LeaseShellTransport.inject``: ``umask 077; : > path && chmod 600
        path`` runs BEFORE the write, so a pre-existing 0644 file (whose mode a
        bare ``>`` would keep) is emptied and made private before any byte exists,
        and a new file is created 0600 by the umask. The command fails on ANY error
        of those steps, and a write counts only once its own byte-count check passes
        (``wc -c`` == N), never an exit code alone. The secret travels on ssh's
        stdin, never in argv.
        """
        assert self._ssh_info is not None, "Call prepare() first"  # noqa: S101 type-narrowing
        assert self._key_path is not None, "Call prepare() first"  # noqa: S101 type-narrowing
        ssh_cmd = _build_ssh_cmd(self._ssh_info, self._key_path)
        # Quote the path before it reaches the remote shell, matching the
        # lease-shell transport and the CLI's SSH inject path.
        quoted_path = shlex.quote(remote_path)
        # The content is secret by definition, so an error raised here is always withheld,
        # whoever the caller is.
        with withheld_scope(True):
            # mkdir -p — quote the command substitution too, so a dirname result
            # containing spaces stays a single argument to mkdir.
            subprocess.run(
                ssh_cmd + [f'mkdir -p "$(dirname {quoted_path})"'],
                capture_output=True,
                text=True,
                check=True,
            )
            # Private before any secret byte exists: `umask 077` makes a NEW file 0600,
            # and `: >` empties a PRE-EXISTING one so the chmod runs on an empty file.
            # `&&` chains make the write run only when both succeeded. The bytes travel
            # on ssh's stdin (never argv), exactly as `LeaseShellTransport.inject` feeds
            # them: `head -c N` writes at most N, and the `wc -c` check makes the write
            # count only once exactly N bytes landed — an exit code alone is never
            # success. Fed as bytes (not text mode) so the count is locale-independent
            # and matches `len(data)`.
            data = content.encode("utf-8")
            if not data:
                shell_cmd = f"umask 077; : > {quoted_path} && chmod 600 {quoted_path}"
            else:
                shell_cmd = (
                    f"umask 077; : > {quoted_path} && chmod 600 {quoted_path} && "
                    f"head -c {len(data)} > {quoted_path} && "
                    f'[ "$(wc -c < {quoted_path} | tr -d " ")" = "{len(data)}" ]'
                )
            result = subprocess.run(ssh_cmd + [shell_cmd], input=data, capture_output=True)
        if result.returncode != 0:
            raise RuntimeError(
                f"Failed to write {remote_path} over SSH: exit {result.returncode} "
                "(remote output withheld) — the private step (chmod 600), the write "
                "or the byte-count check failed"
            )

    def connect(self) -> None:
        """Interactive SSH shell (replaces process via os.execvp — never returns)."""
        assert self._ssh_info is not None, "Call prepare() first"  # noqa: S101 type-narrowing
        assert self._key_path is not None, "Call prepare() first"  # noqa: S101 type-narrowing
        ssh_cmd = _build_ssh_cmd(self._ssh_info, self._key_path)
        os.execvp("ssh", ssh_cmd)

    def validate(self) -> bool:
        """Return True if deployment has SSH port 22 configured."""
        return _extract_ssh_info(self._config.deployment) is not None
