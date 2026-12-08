"""DUT adapter for OpenWrt targets."""

import os
import shlex
import socket
import subprocess
import tarfile
import tempfile
import time
import uuid
from pathlib import Path

from apis.ssh import scp_to

from .base import BaseDut, DutConnectionError


class OpenWrtDut(BaseDut):
    system = "openwrt"

    _WIRELESS_CONF = "/etc/config/wireless"
    _AP_INTERFACES = ("ra0", "rai0", "rax0")

    def release(self):
        """Return the OpenWrt release metadata without changing the DUT."""
        values = {}
        for line in self.shell("cat /etc/openwrt_release").splitlines():
            key, separator, value = line.partition("=")
            if separator:
                values[key] = value.strip("'")
        return values

    def is_ready(self) -> bool:
        """True when every AP interface exists and is configured UP.

        Read-only: callers (fixtures) use this after a restore or reboot to
        decide whether the DUT can accept another test case.
        """
        checks = []
        for iface in self._AP_INTERFACES:
            checks.append(f'[ -e "/sys/class/net/{iface}" ] || echo -n "{iface}:missing "')
            checks.append(
                f'ifconfig "{iface}" 2>/dev/null | grep -q "UP" || echo -n "{iface}:down "'
            )
        problems = self.shell("; ".join(checks) + "; echo")
        return not problems.strip()

    def snapshot_wireless(self) -> str:
        """Return a digest of the wireless configuration to compare later.

        sha256sum is verified present on the target; the digest covers the
        whole /etc/config/wireless file, so any UCI mutation is detected.
        """
        return self.shell(f'sha256sum "{self._WIRELESS_CONF}" | cut -d" " -f1')

    def load_wireless_config(self, config_text: str) -> None:
        """Replace /etc/config/wireless with ``config_text`` and reload Wi-Fi.

        The config is scp'd to a staging file and moved into place, then
        ``wifi restart`` applies it — passing a 14 KB file through a single
        Ansible raw command is unreliable (the connection drops), so the file
        itself travels over scp. Readiness afterwards via
        :meth:`wifi_restart_sync`, which this waits for.
        """
        with tempfile.NamedTemporaryFile("w", suffix=".wireless", delete=False) as handle:
            handle.write(config_text)
            local_path = handle.name
        try:
            username = self._adhoc.group_vars.get("ansible_ssh_user", "root")
            copied = scp_to(f"{username}@{self.ipaddr}", local_path, "/tmp/.mus-wireless.conf")
            if copied.returncode != 0:
                raise DutConnectionError(
                    f"Could not stage wireless config on {self.name}: {copied.stderr}"
                )
        finally:
            os.unlink(local_path)
        self.shell(
            'mv /tmp/.mus-wireless.conf "%s" && chmod 600 "%s"'
            % (self._WIRELESS_CONF, self._WIRELESS_CONF)
        )
        if not self.wifi_restart_sync():
            raise DutConnectionError(
                f"{self.name}: APs did not come up after loading wireless config"
            )

    def wifi_restart_sync(self, wait_sec: int = 30) -> bool:
        """Reload the wireless configuration and wait for APs to come up.

        mtk wifi restart returns without waiting for hostapd, so uptime is
        polled through :meth:`is_ready`. Returns the final readiness.
        """
        self.shell("wifi restart >/dev/null 2>&1; true")
        deadline = time.monotonic() + wait_sec
        while time.monotonic() < deadline:
            if self.is_ready():
                return True
            time.sleep(1)
        return False

    def restore_wireless(self, snapshot_digest: str) -> bool:
        """Verify the wireless config is back to the pre-test digest.

        Read-only: the snapshot itself is the caller's job (currently the
        on-board script keeps an encrypted-settings snapshot on the DUT and
        restores per its own restore-mode policy). This method gives the
        controller a fast, honest check that no mutation survived.
        """
        return self.snapshot_wireless() == snapshot_digest

    def flush_dhcp_leases(self):
        """Forget recorded DHCP leases so a repeated suite cannot exhaust the pool.

        dnsmasq receives SIGHUP instead of a restart, so associated clients
        keep their addresses. The trailing ``true`` keeps the command exiting
        0 when dnsmasq is not running.
        """
        return self.shell(
            "echo > /tmp/dhcp.leases; kill -HUP $(pidof dnsmasq) 2>/dev/null; true"
        )

    def reboot(self):
        """Schedule a reboot after returning the SSH response to the runner."""
        self.shell("nohup sh -c 'sleep 1; reboot' >/dev/null 2>&1 &")

    def wait_for_ssh(self, timeout=120, interval=3):
        """Wait until SSH is accepting connections after a planned reboot."""
        deadline = time.monotonic() + timeout
        last_error = None
        while time.monotonic() < deadline:
            try:
                with socket.create_connection((self.ipaddr, 22), timeout=5):
                    return
            except OSError as error:
                last_error = error
                time.sleep(interval)
        raise TimeoutError(
            f"Timed out waiting {timeout}s for SSH on {self.name} ({self.ipaddr}): "
            f"{last_error}"
        )

    def apply_config_bundle(self, bundle_root, mappings):
        """Back up then replace configured DUT directories from a local bundle.

        This method is intentionally invoked only by the explicit
        ``--apply-dut-config`` pytest option.  It does not reboot the DUT;
        the caller decides whether a reboot is appropriate for the bundle.
        """
        bundle_root = Path(bundle_root).resolve()
        items = []
        for mapping in mappings:
            source = Path(mapping["source"])
            destination = Path(mapping["destination"])
            if source.is_absolute() or ".." in source.parts:
                raise ValueError(f"Invalid config source: {source}")
            if not str(destination).startswith("/etc/"):
                raise ValueError(f"Config destination must be under /etc: {destination}")
            local_source = (bundle_root / source).resolve()
            if not local_source.is_relative_to(bundle_root) or not local_source.is_dir():
                raise ValueError(f"Config directory not found: {local_source}")
            items.append((source, destination, local_source))

        token = uuid.uuid4().hex
        remote_archive = f"/tmp/mus-config-{token}.tar.gz"
        remote_stage = f"/tmp/mus-config-{token}"
        backup_root = f"/tmp/mus-backup-{token}"
        with tempfile.NamedTemporaryFile(suffix=".tar.gz") as archive:
            with tarfile.open(archive.name, "w:gz") as tar:
                for source, _, local_source in items:
                    tar.add(local_source, arcname=str(source))

            username = self._adhoc.group_vars.get("ansible_ssh_user", "root")
            subprocess.run(
                [
                    "scp", "-o", "BatchMode=yes", "-o",
                    "StrictHostKeyChecking=accept-new", archive.name,
                    f"{username}@{self.ipaddr}:{remote_archive}",
                ],
                check=True,
            )

        commands = [
            "set -eu",
            f"mkdir -p {shlex.quote(remote_stage)} {shlex.quote(backup_root)}",
            f"tar -xzf {shlex.quote(remote_archive)} -C {shlex.quote(remote_stage)}",
        ]
        for source, destination, _ in items:
            backup = Path(backup_root, str(destination).lstrip("/"))
            commands.extend(
                [
                    f"mkdir -p {shlex.quote(str(backup.parent))}",
                    f"[ ! -e {shlex.quote(str(destination))} ] || cp -a {shlex.quote(str(destination))} {shlex.quote(str(backup))}",
                    f"rm -rf {shlex.quote(str(destination))}",
                    f"mkdir -p {shlex.quote(str(destination))}",
                    f"tar -C {shlex.quote(str(Path(remote_stage, source)))} -cf - . | tar -C {shlex.quote(str(destination))} -xf -",
                ]
            )
        commands.extend(
            [
                f"rm -rf {shlex.quote(remote_stage)} {shlex.quote(remote_archive)}",
            ]
        )
        self.shell("; ".join(commands))
        return backup_root
