"""Thin wrappers around the system ssh/scp clients used by the test controller.

Every remote call made from the controller (LANforge server, DUT) goes through
here so the connection options and timeouts live in one place.
"""

from __future__ import annotations

import subprocess

# Fail instead of prompting for a password, and trust a host on first contact.
_SSH_OPTS = ("-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new")


def ssh(
    target: str, command: str, *, timeout: float = 60
) -> subprocess.CompletedProcess:
    """Run ``command`` on ``target`` (``user@host``).

    Returns the CompletedProcess without raising on a non-zero exit code;
    ``result.args`` holds the exact argv for logging. Raises
    ``subprocess.TimeoutExpired`` when ``timeout`` elapses.
    """
    return subprocess.run(
        ["ssh", *_SSH_OPTS, target, command],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def scp_from(
    target: str, remote_path: str, local_path, *, timeout: float = 30
) -> subprocess.CompletedProcess:
    """Copy ``remote_path`` on ``target`` to ``local_path``.

    Uses ``-O`` (legacy SCP protocol) as the LANforge server requires it.
    """
    return subprocess.run(
        ["scp", "-O", *_SSH_OPTS, f"{target}:{remote_path}", str(local_path)],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def scp_to(
    target: str, local_path, remote_path: str, *, timeout: float = 60
) -> subprocess.CompletedProcess:
    """Copy ``local_path`` on the controller to ``remote_path`` on ``target``.

    Uses ``-O`` (legacy SCP protocol) for the same reason as scp_from; the
    OpenWrt dropbear server lacks SFTP support.
    """
    return subprocess.run(
        ["scp", "-O", *_SSH_OPTS, str(local_path), f"{target}:{remote_path}"],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
