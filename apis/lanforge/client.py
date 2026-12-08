"""LANforge REST client — mirrors sw8-mgmt TrafficGenerator pattern.

Talks directly to the LANforge JSON API (http://<host>:8080) using
requests, with no subprocess / SSH overhead.

Security flag constants and add_sta payload are taken from the validated
lf_station_connect_kpi.py (already proven to work against this LANforge).

MAC address note:
    "xx:xx:xx:xx:*:xx" is the LANforge wildcard pattern that instructs the
    server to assign a randomised MAC.  "xx" = random hex nibble pair,
    "*"  = auto-increment per station index.
    Sending "NA" or omitting mac causes the 400 error seen in the GUI log:
    "Cannot create WiFi station/AP with 'NA' for MAC address."
"""
from __future__ import annotations

import time
from typing import Dict, List, Optional

import requests

# ── station create flags (from lf_station_connect_kpi.py / add_sta.py) ───────
_CREATE_ADMIN_DOWN = 0x1000000000
_WPA2_ENABLE       = 0x400
_USE_WPA3          = 0x10000000000
_USE_OWE           = 0x2000000000000

# ── set_port admin-up flags (validated) ──────────────────────────────────────
_SET_PORT_CURRENT_FLAGS = 2147483648
_SET_PORT_INTEREST      = 75513858

# security mode -> (sta_flags, ieee80211w, use_blank_key)
_SECURITY_MAP = {
    "open":                  (_CREATE_ADMIN_DOWN,                            0, True),
    "wpa2-psk":              (_CREATE_ADMIN_DOWN | _WPA2_ENABLE,             1, False),
    "wpa3-sae-h2e":          (_CREATE_ADMIN_DOWN | _USE_WPA3,                2, False),
    "wpa2-wpa3-transition":  (_CREATE_ADMIN_DOWN | _WPA2_ENABLE | _USE_WPA3, 1, False),
    "owe":                   (_CREATE_ADMIN_DOWN | _USE_OWE,                 2, True),
}


class LanforgeClient:
    """High-level LANforge client modelled after sw8-mgmt TrafficGenerator.

    Usage (mirrors topo.tg pattern):
        lf = LanforgeClient("192.168.5.5")
        stations = lf.create_stations("wiphy0", "sta2g", 2,
                                       "AP_MTK_2G", "wpa2-psk", "TestPassphrase1234")
        lf.wait_for_phantom(stations)
        lf.admin_up(stations)
        result  = lf.wait_for_ip(stations, timeout=120)
        status  = lf.get_station_status(stations)
        lf.cleanup(stations)
    """

    def __init__(self, host: str, port: int = 8080, shelf: int = 1, resource: int = 1):
        self.host = host
        self.port = port
        self.shelf = shelf
        self.resource = resource
        self._base = f"http://{host}:{port}"

    # ── internal helpers ──────────────────────────────────────────────────────

    def _get(self, path: str) -> dict:
        r = requests.get(f"{self._base}/{path.lstrip('/')}", timeout=15)
        r.raise_for_status()
        return r.json()

    def _post(self, cmd: str, params: dict) -> None:
        r = requests.post(
            f"{self._base}/cli-json/{cmd}",
            json=params,
            timeout=15,
        )
        r.raise_for_status()

    def _port_url(self, name: str) -> str:
        return f"port/{self.shelf}/{self.resource}/{name}"

    # ── public API ────────────────────────────────────────────────────────────

    def create_stations(
        self,
        radio: str,
        prefix: str,
        num: int,
        ssid: str,
        security: str,
        passwd: str = "",
        stagger_s: float = 0.05,
    ) -> List[str]:
        """Create *num* virtual stations on *radio* and return their names.

        Stations are created admin-DOWN; call wait_for_phantom() then admin_up().
        Payload mirrors the validated lf_station_connect_kpi.py exactly.
        mac="xx:xx:xx:xx:*:xx" tells LANforge to auto-assign a random MAC.
        """
        sta_flags, pmf, blank_key = _SECURITY_MAP.get(
            security, (_CREATE_ADMIN_DOWN, 0, True)
        )
        key = "[BLANK]" if blank_key else passwd

        names: List[str] = []
        for i in range(1, num + 1):
            name = f"{prefix}{i:03d}"
            self._post("add_sta", {
                "shelf":      self.shelf,
                "resource":   self.resource,
                "radio":      radio,
                "sta_name":   name,
                "ssid":       ssid,
                "key":        key,
                "flags":      sta_flags,
                "ieee80211w": pmf,
                "mac":        "xx:xx:xx:xx:*:xx",
                "mode":       0,
                "rate":       "DEFAULT",
            })
            names.append(name)
            if stagger_s:
                time.sleep(stagger_s)

        return names

    def wait_for_phantom(self, station_names: List[str], timeout: int = 60) -> None:
        """Wait until all stations are non-phantom (kernel interface created).

        Must be called after create_stations() and before admin_up().
        Mirrors wait_until_ports_appear() from lf_station_connect_kpi.py.
        """
        deadline = time.monotonic() + timeout
        pending = set(station_names)
        while pending and time.monotonic() < deadline:
            for name in list(pending):
                try:
                    iface = self._get(
                        f"{self._port_url(name)}?fields=phantom"
                    ).get("interface", {})
                    if not iface.get("phantom", True):
                        pending.discard(name)
                except Exception:
                    pass
            if pending:
                time.sleep(1)
        if pending:
            raise TimeoutError(
                f"Stations still phantom after {timeout}s: {sorted(pending)}"
            )

    def admin_up(self, station_names: List[str], pre_sleep: float = 5.0) -> None:
        """Bring stations admin-UP.

        pre_sleep lets kernel interfaces fully settle after phantom clears.
        Inter-station sleep of 1.0s matches the validated script timing.
        """
        time.sleep(pre_sleep)
        for name in station_names:
            self._post("set_port", {
                "shelf":         self.shelf,
                "resource":      self.resource,
                "port":          name,
                "current_flags": _SET_PORT_CURRENT_FLAGS,
                "interest":      _SET_PORT_INTEREST,
            })
            time.sleep(1.0)

    def wait_for_ip(
        self,
        station_names: List[str],
        timeout: int = 120,
    ) -> Dict[str, Optional[str]]:
        """Poll until every station has a non-zero IP or timeout expires.

        Returns {name: ip_or_None}.
        """
        deadline = time.time() + timeout
        result = {n: None for n in station_names}
        pending = set(station_names)

        while pending and time.time() < deadline:
            for name in list(pending):
                try:
                    iface = self._get(self._port_url(name)).get("interface", {})
                    ip = iface.get("ip", "")
                    phantom = iface.get("phantom", True)
                    if not phantom and ip and ip not in ("", "0.0.0.0"):
                        result[name] = ip
                        pending.discard(name)
                except Exception:
                    pass
            if pending:
                time.sleep(2)

        return result

    def get_station_status(self, station_names: List[str]) -> Dict[str, dict]:
        """Return per-station dict with ip, ssid, ap, 4way_us, cx_us."""
        out = {}
        for name in station_names:
            try:
                iface = self._get(self._port_url(name)).get("interface", {})
                out[name] = {
                    "ip":      iface.get("ip", ""),
                    "ssid":    iface.get("ssid", ""),
                    "ap":      iface.get("ap", ""),
                    "phantom": iface.get("phantom", True),
                    "4way_us": iface.get("4way time (us)", 0),
                    "cx_us":   iface.get("cx time (us)", 0),
                }
            except Exception as exc:
                out[name] = {"error": str(exc)}
        return out

    def cleanup(self, station_names: List[str]) -> None:
        """Admin-down then remove stations (mirrors delete_stations()).

        Admin-down first so the AP gets deauth frames and clears its AID table.
        """
        for name in station_names:
            try:
                self._post("set_port", {
                    "shelf":         self.shelf,
                    "resource":      self.resource,
                    "port":          name,
                    "current_flags": 2147483649,  # admin-down
                    "interest":      _SET_PORT_INTEREST,
                })
            except Exception:
                pass
        if station_names:
            time.sleep(3)
        for name in station_names:
            try:
                self._post("rm_vlan", {
                    "shelf":    self.shelf,
                    "resource": self.resource,
                    "port":     name,
                })
            except Exception:
                pass

    def cleanup_all_test_stations(
        self, prefixes: tuple = ("sta2g", "sta5g", "sta6g")
    ) -> List[str]:
        """Remove all stations whose alias starts with a known test prefix."""
        data = self._get(f"port/{self.shelf}/{self.resource}/list")
        to_remove = []
        for item in data.get("interfaces", []):
            for _, pv in item.items():
                alias = pv.get("alias", "")
                if any(alias.startswith(p) for p in prefixes):
                    to_remove.append(alias)
        self.cleanup(to_remove)
        return to_remove

    def teardown(self) -> None:
        """Alias for cleanup_all_test_stations — mirrors tg.teardown()."""
        self.cleanup_all_test_stations()
