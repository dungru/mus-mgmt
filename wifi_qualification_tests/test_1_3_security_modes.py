"""Allure-visible cases for 1.3 Client Connectivity - Security Modes.

SpaceX/Candela Wi-Fi Chipset Qualification Test Scenarios, test 1.3.
DUT: MT7999 tri-band AP (ra0=2.4G, rai0=5G, rax0=6G) at 192.168.5.106.

Step 1 – DUT: reconfigure all bands to the target security mode and verify
         the AP beacons advertise the correct AKM/cipher via hostapd_cli.
Step 2 – LANforge: create 2 virtual stations (1x wiphy0/2G + 1x wiphy1/5G),
         bring them up, wait for DHCP IP assignment, attach status to Allure.
         KPI thresholds are intentionally bypassed in this experimental run.
Step 3 – DUT: restore original UCI encryption settings.
"""

from __future__ import annotations

import json
from pathlib import Path

import allure
import pytest

from functional_tests.on_board_runner import on_board_script_fixture


# ── DUT-side on-board script ──────────────────────────────────────────────────
security_modes_script = on_board_script_fixture(
    local_script=(
        Path(__file__).parent
        / "on_board_scripts"
        / "test_1_3_security_modes.sh"
    ),
    remote_script="/tmp/mus-test-security-modes.sh",
    fixture_name="security_modes_script",
)

# ── Station config per band ───────────────────────────────────────────────────
# (radio, prefix, ssid_idx_key)  — passwd and SSID resolved at runtime from DUT JSON
_BAND_CFG = [
    ("wiphy0", "sta2g", "ssid_idx=0"),
    ("wiphy1", "sta5g", "ssid_idx=1"),
]

# ── Test cases ────────────────────────────────────────────────────────────────
CASES = (
    (1, "open",                 "Open (no authentication)",          "AP beacons with an open BSS on all bands; no RSN IE present."),
    (2, "wpa2-psk",             "WPA2-PSK (PMF optional)",           "AP advertises RSN with CCMP cipher and PSK AKM; PMF optional."),
    (3, "wpa3-sae-h2e",         "WPA3-SAE H2E (PMF required)",       "AP advertises SAE AKM with H2E-only flag; PMF required."),
    (4, "wpa2-wpa3-transition",  "WPA2/WPA3 Transition (PMF optional)","AP advertises both PSK and SAE AKMs simultaneously; PMF optional."),
    (5, "wpa3-enterprise",      "WPA3-Enterprise 802.1X/RADIUS",     "AP configured with EAP/RADIUS AKM; skipped until RADIUS is available."),
    (6, "owe",                  "OWE (PMF required)",                "AP advertises OWE AKM; PMF required; encrypted open association."),
)

# ── security modes not yet supported by LanforgeClient → skip Step 2 ─────────
_SKIP_LANFORGE_STEP2 = {"wpa3-enterprise"}


@pytest.mark.wifi_qualification
@pytest.mark.parametrize(
    "number,case_id,title,expected",
    [pytest.param(*case, id=f"case-{case[0]}-{case[1]}") for case in CASES],
)
def test_1_3_security_modes(
    security_modes_script,
    lanforge,
    request,
    number,
    case_id,
    title,
    expected,
):
    """Configure one security mode on all bands, verify DUT advertisement, then run LANforge clients."""
    allure.dynamic.title(f"1.3 Security Modes {number}: {title}")
    allure.dynamic.description(
        f"**Test purpose:** Configure the DUT to use {title} on all three bands "
        f"(ra0 2.4G / rai0 5G / rax0 6G) and verify the AP correctly advertises "
        f"the AKM and cipher suite.\n\n"
        f"**Expected result:** {expected}\n\n"
        "Step 1: DUT script (MUS_RESULT_V1) sets security mode; restore deferred to Step 3.\n\n"
        "Step 2: 2 LANforge virtual stations (1×2G + 1×5G) associate and obtain DHCP IP. "
        "KPI thresholds bypassed — association + IP assignment is the only pass criterion.\n\n"
        "Step 3: DUT restored to original UCI encryption settings."
    )

    # ── Step 1: DUT sets security mode ───────────────────────────────────────
    with allure.step(f"Step 1 – DUT: set and verify {title} advertisement"):
        security_modes_script.run_case(str(number), restore_mode_override="never")

    # ── Step 2: LANforge 2-station association ────────────────────────────────
    stations: list[str] = []
    try:
        if request.config.getoption("--skip-lanforge"):
            return

        if case_id in _SKIP_LANFORGE_STEP2:
            with allure.step("Step 2 – LANforge: skipped (RADIUS not available)"):
                pytest.skip(f"{title}: skipped until RADIUS is available")

        ssid_2g, passwd_2g = lanforge.network("2G", "AP_MTK_2G", "12345678")
        ssid_5g, passwd_5g = lanforge.network("5G", "AP_MTK_5G", "12345678")

        lf = lanforge.lf

        with allure.step(f"Step 2 – LANforge: create 2 stations for {title}"):
            sta_2g = lf.create_stations(
                radio="wiphy0", prefix="sta2g", num=1,
                ssid=ssid_2g, security=case_id, passwd=passwd_2g,
            )
            sta_5g = lf.create_stations(
                radio="wiphy1", prefix="sta5g", num=1,
                ssid=ssid_5g, security=case_id, passwd=passwd_5g,
            )
            stations = sta_2g + sta_5g
            allure.attach(
                json.dumps({"stations": stations, "security": case_id}, indent=2),
                "stations created",
                allure.attachment_type.JSON,
            )

        with allure.step("Step 2 – LANforge: wait for stations to become non-phantom"):
            lf.wait_for_phantom(stations, timeout=60)

        with allure.step("Step 2 – LANforge: admin-up stations"):
            lf.admin_up(stations)

        with allure.step("Step 2 – LANforge: wait for IP assignment (timeout 120s)"):
            result = lf.wait_for_ip(stations, timeout=180)
            allure.attach(
                json.dumps(result, indent=2),
                "IP assignment result",
                allure.attachment_type.JSON,
            )

        with allure.step("Step 2 – LANforge: collect station status"):
            status = lf.get_station_status(stations)
            allure.attach(
                json.dumps(status, indent=2),
                "station status",
                allure.attachment_type.JSON,
            )

        # KPI bypass: only assert that every station got a non-zero IP
        with allure.step("Step 2 – Assert: all stations obtained an IP address"):
            for name, ip in result.items():
                assert ip and ip != "0.0.0.0", \
                    f"Station {name!r} did not obtain an IP address"

    finally:
        if stations:
            lf.cleanup(stations)

        # ── Step 3: restore DUT ───────────────────────────────────────────────
        with allure.step("Step 3 – DUT: restore original security settings"):
            security_modes_script.run_restore()
