"""LANforge server access for the Wi-Fi qualification suite.

``LANforgeRunner`` drives the Candela py-scripts over SSH; the station
lifecycle itself goes through :class:`~apis.lanforge.client.LanforgeClient`
(REST), which the fixture attaches as ``runner.lf``.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import tempfile

import allure
import pytest

from apis.ssh import scp_from, ssh

from .kpi import check_kpi

_BAND_TO_IDX = {"2g": "0", "5g": "1", "6g": "2"}

DEFAULT_PYTHON = "/home/lanforge/scripts/venv-3.11/bin/python3"


class FrameworkSetupError(RuntimeError):
    """A controller or DUT preparation failure that prevents case execution."""


class LANforgeRunError(RuntimeError):
    """A LANforge py-script returned a non-zero exit code."""


class LANforgeRunner:
    """Run a LANforge py-script on the LANforge server over SSH."""

    def __init__(
        self,
        lf_config: dict,
        dut_name: str = "",
        wireless_networks: dict | None = None,
    ):
        self.host = lf_config["host"]
        self.user = lf_config["user"]
        self.scripts_path = lf_config["scripts_path"]
        self.python = lf_config.get("python", DEFAULT_PYTHON)
        self._subs: dict[str, str] = {
            "LF_MGR_IP": lf_config["host"],
            "UPSTREAM_PORT": lf_config["upstream_port"],
            "REPORT_PATH": lf_config.get("report_path", "/home/lanforge/lf_reports"),
            "TEST_RIG": lf_config.get("test_rig", "LANforge"),
            "USE_DUT_NAME": dut_name,
        }
        if wireless_networks:
            for band, idx in _BAND_TO_IDX.items():
                net = wireless_networks.get(f"ssid_idx={idx}", {})
                self._subs[f"SSID_{band.upper()}"] = net.get("SSID_USED", "")
                self._subs[f"PASSWD_{band.upper()}"] = net.get("SSID_PW_USED", "[BLANK]")

    @property
    def target(self) -> str:
        return f"{self.user}@{self.host}"

    def network(
        self, band: str, default_ssid: str = "", default_passwd: str = ""
    ) -> tuple[str, str]:
        """Return the (ssid, password) the DUT JSON declares for a band.

        Falls back to the caller's defaults when the JSON omits that band, so a
        test can state what it expects instead of reaching into the table.
        """
        key = band.upper()
        return (
            self._subs.get(f"SSID_{key}") or default_ssid,
            self._subs.get(f"PASSWD_{key}") or default_passwd,
        )

    def check_health(self) -> None:
        """Fail fast when the LANforge server or its script tree is unreachable."""
        probe = ssh(
            self.target,
            f"test -f {self.scripts_path}/test_ip_connection.py && echo ok",
            timeout=30,
        )
        if probe.returncode != 0 or "ok" not in probe.stdout:
            raise FrameworkSetupError(
                f"LANforge SSH health check failed (rc={probe.returncode}): {probe.stderr}"
            )

    def cleanup_stations(self) -> None:
        """Remove every LANforge station, CX and endpoint (full sanitize).

        DUT-side cleanup is a DUT responsibility (``OpenWrtDut`` methods) and
        is not done here: the runner only knows the LANforge server.
        """
        result = ssh(
            self.target,
            f"cd {self.scripts_path} && {self.python} lf_cleanup.py"
            f" --mgr {self.host} --sanitize",
            timeout=120,
        )
        allure.attach(
            result.stdout + result.stderr,
            "LANforge sanitize",
            allure.attachment_type.TEXT,
        )
        if result.returncode != 0:
            raise FrameworkSetupError(
                f"LANforge sanitize failed (rc={result.returncode}): {result.stderr}"
            )

    def run_suite_entry(self, entry: dict) -> None:
        """Execute one test_suites entry; raise LANforgeRunError on non-zero exit."""
        if entry.get("enabled", "TRUE") == "FALSE":
            return  # band disabled in JSON; continue band loop

        script = entry["command"]
        args_str = " ".join(entry.get("args_list", []))
        for placeholder, value in self._subs.items():
            args_str = args_str.replace(placeholder, value)

        result = self._run(
            f"cd {self.scripts_path} && {self.python} {script} {args_str}",
            "LANforge test command",
        )
        allure.attach(result.stdout, "LANforge stdout", allure.attachment_type.TEXT)

        # Pull back the result JSON if lf_station_connect_kpi.py was used.
        kpi_result = self._fetch_kpi_result(args_str)

        if kpi_result is not None:
            # lf_station_connect_kpi.py exits 1 on a KPI breach; let the
            # threshold check raise the descriptive failure instead.
            self._assert_kpi(kpi_result)
        elif result.returncode != 0:
            raise LANforgeRunError(f"{script} failed (rc={result.returncode})")

    def _run(self, remote_cmd: str, attachment_name: str) -> subprocess.CompletedProcess:
        result = ssh(self.target, remote_cmd, timeout=720)
        record = "$ " + shlex.join(result.args) + "\n"
        record += f"exit_code={result.returncode}\n"
        record += "--- stdout ---\n" + result.stdout
        record += "\n--- stderr ---\n" + result.stderr
        allure.attach(record, attachment_name, allure.attachment_type.TEXT)
        return result

    def _fetch_kpi_result(self, args_str: str) -> dict | None:
        """SCP the result JSON from the LANforge server; None when not produced."""
        match = re.search(r"--result_json\s+(\S+)", args_str)
        if not match:
            return None
        remote_json = match.group(1)
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tmp:
            tmp_path = tmp.name
        try:
            copied = scp_from(self.target, remote_json, tmp_path, timeout=30)
            if copied.returncode != 0:
                allure.attach(
                    f"SCP of {remote_json} failed: {copied.stderr}",
                    "KPI result fetch error",
                    allure.attachment_type.TEXT,
                )
                return None
            with open(tmp_path) as handle:
                data = json.load(handle)
            allure.attach(
                json.dumps(data, indent=2),
                "LANforge KPI result",
                allure.attachment_type.JSON,
            )
            return data
        except Exception as error:  # noqa: BLE001 - a missing report must not mask the run
            allure.attach(str(error), "KPI result parse error", allure.attachment_type.TEXT)
            return None
        finally:
            os.unlink(tmp_path)

    def _assert_kpi(self, kpi: dict) -> None:
        """Fail the test with every breached threshold listed."""
        failures = check_kpi(kpi)
        if failures:
            pytest.fail("LANforge KPI failure:\n" + "\n".join(failures), pytrace=False)
