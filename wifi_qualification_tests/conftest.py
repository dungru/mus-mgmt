"""Controller-side bootstrap for the SpaceX/Candela Wi-Fi qualification suite."""

from __future__ import annotations

import json
import shlex
import traceback
from pathlib import Path

import allure
import pytest
from ansible import context
from ansible.module_utils.common.collections import ImmutableDict
from ansible.utils import display

from apis.ansible import AdHoc
from apis.lanforge import LanforgeClient
from apis.dut import create_dut
from apis.ssh import scp_from, ssh
from apis.utils import AttrDict
from functional_tests.on_board_runner import (
    OnBoardFrameworkError,
    RESTORE_MODES,
)


ENVIRONMENTS_DIR = Path(__file__).parent / "environments"
CANDELA_DIR = Path(__file__).parent / "candela"

_BAND_TO_IDX = {"2g": "0", "5g": "1", "6g": "2"}


class FrameworkSetupError(RuntimeError):
    """A controller or DUT preparation failure that prevents case execution."""


class LANforgeRunError(RuntimeError):
    """A LANforge py-script returned a non-zero exit code."""


class LANforgeRunner:
    """Run a LANforge py-script on the LANforge server via SSH (BatchMode=yes)."""

    def __init__(self, lf_config: dict, dut_name: str = "", wireless_networks: dict | None = None):
        self.host = lf_config["host"]
        self.user = lf_config["user"]
        self.scripts_path = lf_config["scripts_path"]
        self.python = lf_config.get("python", "/home/lanforge/scripts/venv-3.11/bin/python3")
        self._subs: dict[str, str] = {
            "LF_MGR_IP":      lf_config["host"],
            "UPSTREAM_PORT":  lf_config["upstream_port"],
            "REPORT_PATH":    lf_config.get("report_path", "/home/lanforge/lf_reports"),
            "TEST_RIG":       lf_config.get("test_rig", "LANforge"),
            "USE_DUT_NAME":   dut_name,
        }
        if wireless_networks:
            for band, idx in _BAND_TO_IDX.items():
                net = wireless_networks.get(f"ssid_idx={idx}", {})
                self._subs[f"SSID_{band.upper()}"]   = net.get("SSID_USED", "")
                self._subs[f"PASSWD_{band.upper()}"] = net.get("SSID_PW_USED", "[BLANK]")

    @property
    def target(self):
        return f"{self.user}@{self.host}"

    def _run(self, remote_cmd, attachment_name):
        result = ssh(self.target, remote_cmd, timeout=720)
        record = "$ " + shlex.join(result.args) + "\n"
        record += f"exit_code={result.returncode}\n"
        record += "--- stdout ---\n" + result.stdout
        record += "\n--- stderr ---\n" + result.stderr
        allure.attach(record, attachment_name, allure.attachment_type.TEXT)
        return result

    def cleanup_stations(self) -> None:
        """Remove every LANforge station, CX and endpoint (full sanitize).

        DUT-side cleanup is a DUT responsibility (``OpenWrtDut`` methods) and
        is not done here: the runner only knows the LANforge server.
        """
        result = ssh(
            self.target,
            f"cd {self.scripts_path} && {self.python} lf_cleanup.py --mgr {self.host} --sanitize",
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

        remote_cmd = f"cd {self.scripts_path} && {self.python} {script} {args_str}"
        result = self._run(remote_cmd, "LANforge test command")
        allure.attach(result.stdout, "LANforge stdout", allure.attachment_type.TEXT)

        # Pull back result JSON if lf_station_connect_kpi.py was used
        kpi_result = self._fetch_kpi_result(args_str)

        if kpi_result is not None:
            # lf_station_connect_kpi.py exits 1 on KPI threshold failure;
            # let _assert_kpi produce the descriptive pytest.fail message.
            self._assert_kpi(kpi_result)
        elif result.returncode != 0:
            raise LANforgeRunError(
                f"{script} failed (rc={result.returncode})"
            )

    def _fetch_kpi_result(self, args_str: str) -> dict | None:
        """SCP the result JSON from LANforge server; return parsed dict or None."""
        import re, tempfile, os
        m = re.search(r"--result_json\s+(\S+)", args_str)
        if not m:
            return None
        remote_json = m.group(1)
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tmp:
            tmp_path = tmp.name
        try:
            cp = scp_from(self.target, remote_json, tmp_path, timeout=30)
            if cp.returncode != 0:
                allure.attach(
                    f"SCP of {remote_json} failed: {cp.stderr}",
                    "KPI result fetch error",
                    allure.attachment_type.TEXT,
                )
                return None
            with open(tmp_path) as f:
                data = json.load(f)
            allure.attach(
                json.dumps(data, indent=2),
                "LANforge KPI result",
                allure.attachment_type.JSON,
            )
            return data
        except Exception as exc:
            allure.attach(str(exc), "KPI result parse error", allure.attachment_type.TEXT)
            return None
        finally:
            os.unlink(tmp_path)

    def _assert_kpi(self, kpi: dict) -> None:
        """Assert KPI thresholds; pytest.fail with a detailed message on breach."""
        failures = []
        pct      = kpi.get("success_pct", 0)
        mean     = kpi.get("mean_connect_time_s")
        cfg      = kpi.get("config", {})
        min_pct  = cfg.get("min_success_pct", 100)
        max_time = cfg.get("max_connect_time_s", 2.0)
        succeeded     = kpi.get("succeeded")
        total_stations = kpi.get("total_stations")

        if not kpi.get("kpi_assoc_pass", False):
            failures.append(
                f"Association success {pct}% < required {min_pct}%"
                f" ({succeeded}/{total_stations} stations got IP)"
            )
        if not kpi.get("kpi_time_pass", False):
            failures.append(
                f"Mean connect time {mean}s > threshold {max_time}s"
            )
        if failures:
            import pytest as _pytest
            msg = "LANforge KPI failure:" + chr(10) + chr(10).join(failures)
            _pytest.fail(msg, pytrace=False)


def pytest_addoption(parser):
    group = parser.getgroup("wifi qualification test controls")
    group.addoption("--environment", action="store", default="dut106")
    group.addoption("--ssh-health-timeout", type=int, default=120)
    group.addoption(
        "--continue-on-failure",
        action="store_true",
        help="Run every case after failures and remove DUT scripts at the end (CI/CD).",
    )
    group.addoption(
        "--restore-mode",
        choices=RESTORE_MODES,
        default=None,
        help="DUT restore policy. Defaults to on-success; always when --continue-on-failure.",
    )
    group.addoption(
        "--skip-lanforge",
        action="store_true",
        help="Skip Step 2 (LANforge client association); run DUT-only verification.",
    )


def _maxfail_was_supplied(config):
    args = config.invocation_params.args
    return any(
        a == "-x" or a == "--maxfail" or a.startswith("--maxfail=")
        for a in args
    )


def pytest_configure(config):
    config.addinivalue_line("markers", "wifi_qualification: SpaceX/Candela qualification suite")

    if config.getoption("--continue-on-failure"):
        restore_mode = config.getoption("--restore-mode")
        if restore_mode not in (None, "always"):
            raise pytest.UsageError("--continue-on-failure requires --restore-mode=always")
        config.option.maxfail = 0
    elif not _maxfail_was_supplied(config):
        config.option.maxfail = 1


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    state = getattr(item.module, "_mus_on_board_run_state", None)
    if state is None or not report.failed:
        return
    state.failed = True
    state.failures.append(f"{item.nodeid} [{report.when}]")
    if call.excinfo is not None and isinstance(call.excinfo.value, OnBoardFrameworkError):
        state.framework_failed = True
        item.session.shouldstop = (
            "On-board framework/restore failure: DUT baseline is not trustworthy"
        )


@pytest.fixture(scope="session")
def adhoc(request):
    env_name = request.config.getoption("--environment")
    inv = ENVIRONMENTS_DIR / f"{env_name}.yml"
    if not inv.is_file():
        raise pytest.UsageError(f"Environment file not found: {inv}")
    context.CLIARGS = ImmutableDict(
        connection="smart",
        verbosity=request.config.getoption("--verbosity"),
        become_user="root",
        become_method="sudo",
    )
    display.Display().verbosity = request.config.getoption("--verbosity")
    return AdHoc(str(inv))


@pytest.fixture(scope="session")
def topo(adhoc):
    result = AttrDict()
    with allure.step("Framework setup: build DUT connections"):
        for host in adhoc.hosts:
            system = host.vars.get("vars", {}).get("dut_system")
            if system is None:
                raise pytest.UsageError(f"{host.name} must declare vars.dut_system")
            result[host.name] = create_dut(adhoc, host, system, ["CLI"])
    return result


@pytest.fixture(scope="session", autouse=True)
def dut_ready(request, topo):
    """Verify SSH health before any test body runs."""
    try:
        timeout = request.config.getoption("--ssh-health-timeout")
        with allure.step("Framework setup: verify DUT SSH and shell"):
            for dut in topo.values():
                dut.wait_for_ssh(timeout)
                resp = dut.shell("echo mus-mgmt-qualification-ready")
                if resp.strip() != "mus-mgmt-qualification-ready":
                    raise RuntimeError(f"Unexpected health-check from {dut.name}: {resp!r}")
        return topo
    except Exception as error:
        allure.attach(traceback.format_exc(), "framework setup traceback", allure.attachment_type.TEXT)
        allure.attach(f"{type(error).__name__}: {error}", "framework setup error", allure.attachment_type.TEXT)
        raise FrameworkSetupError("DUT framework setup failed") from error


@pytest.fixture(scope="session")
def lanforge(request, adhoc):
    """Connect to the LANforge server configured in the environment YAML.

    Returns None when --skip-lanforge is set so tests can skip Step 2 cheaply.
    """
    if request.config.getoption("--skip-lanforge"):
        return None
    lf_config = adhoc.group_vars.get("lanforge")
    if lf_config is None:
        raise pytest.UsageError(
            "Environment YAML must declare vars.lanforge "
            "(host, user, scripts_path, upstream_port)"
        )
    lf_dut_json = lf_config.get("lf_dut_json", "ct_MTK7999_dut.json")
    dut_json_path = CANDELA_DIR / lf_dut_json
    if not dut_json_path.is_file():
        raise pytest.UsageError(f"LANforge DUT JSON not found: {dut_json_path}")
    dut_data = json.loads(dut_json_path.read_text())
    test_dut = dut_data.get("test_dut", {})
    dut_name = test_dut.get("USE_DUT_NAME", "")
    wireless_networks = test_dut.get("wireless_network_dict", {})

    with allure.step(f"Framework setup: verify LANforge SSH (DUT={dut_name})"):
        scripts_path = lf_config["scripts_path"]
        user = lf_config["user"]
        host = lf_config["host"]
        check = ssh(
            f"{user}@{host}",
            f"test -f {scripts_path}/test_ip_connection.py && echo ok",
            timeout=30,
        )
        if check.returncode != 0 or "ok" not in check.stdout:
            raise FrameworkSetupError(
                f"LANforge SSH health check failed (rc={check.returncode}): {check.stderr}"
            )

    runner = LANforgeRunner(lf_config, dut_name=dut_name, wireless_networks=wireless_networks)
    runner.lf = LanforgeClient(
        host=lf_config["host"],
        port=lf_config.get("port", 8080),
        shelf=lf_config.get("shelf", 1),
        resource=lf_config.get("resource", 1),
    )

    with allure.step("Framework setup: clean up LANforge virtual stations"):
        runner.cleanup_stations()

    yield runner

    # Teardown runs on pass, fail and interruption, so an aborted session
    # cannot leave virtual stations behind for the next user. A failure here
    # is reported but never masks the test result.
    with allure.step("Framework teardown: clean up LANforge virtual stations"):
        try:
            runner.cleanup_stations()
        except FrameworkSetupError as error:
            allure.attach(
                f"{type(error).__name__}: {error}",
                "LANforge teardown warning (ignored)",
                allure.attachment_type.TEXT,
            )


@pytest.fixture(autouse=True)
def lf_cleanup_per_test(lanforge, topo):
    """Clear leftover state before each case: LANforge stations, then DUT leases.

    The radios are deliberately not restarted here: a restart costs ~10 s per
    case and previously disrupted the DUT management path.
    """
    for dut in topo.values():
        flush = getattr(dut, "flush_dhcp_leases", None)
        if flush is not None:
            with allure.step(f"Pre-test: flush DHCP leases on {dut.name}"):
                flush()
    if lanforge is not None:
        with allure.step("Pre-test: clean up LANforge stations"):
            lanforge.cleanup_stations()


@pytest.fixture(scope="session")
def tests_json():
    """Load the Candela test-suite JSON for test 1.3 and return the test_suites dict."""
    json_path = CANDELA_DIR / "ct_1_3_security_modes_tests.json"
    if not json_path.is_file():
        raise pytest.UsageError(f"Candela test JSON not found: {json_path}")
    data = json.loads(json_path.read_text())
    return data["test_suites"]
