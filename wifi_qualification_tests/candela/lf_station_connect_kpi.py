#!/usr/bin/env python3
"""
lf_station_connect_kpi.py  –  LANforge virtual-station connect-time KPI collector.

Runs on the LANforge server.  For each run:
  1. Removes any leftover stations with the same prefix.
  2. Creates N virtual stations on a given radio with the specified security.
  3. Admin-ups all stations and starts a per-second poll loop.
  4. Records, per station: time-to-associate (ap field non-empty) and
     time-to-ip (ip field != 0.0.0.0).
  5. Writes a JSON result file and prints a one-line summary.
  6. Exits 0 if all KPIs pass, 1 if any KPI fails, 2 on framework error.

Security flag mapping (LANforge station flags field):
  open  : 0x10          (DHCP only)
  wpa2  : 0x10 | 0x400
  wpa3  : 0x10 | 0x800
  owe   : 0x10 | 0x20000

Usage:
  python3 lf_station_connect_kpi.py \\
      --mgr 192.168.5.5 --radio wiphy0 \\
      --ssid AP_MTK_2G --passwd 12345678 --security wpa2 \\
      --num_stations 10 --timeout 120 \\
      --result_json /tmp/lf_kpi_result.json \\
      --max_connect_time_s 2.0 --min_success_pct 100
"""

import argparse
import json
import subprocess
import sys
import time

# ---------------------------------------------------------------------------
# LANforge REST helpers
# ---------------------------------------------------------------------------

MGR_PORT = 8080


def _url(mgr, path):
    return f"http://{mgr}:{MGR_PORT}{path}"


def rest_get(mgr, path):
    r = subprocess.run(
        ["curl", "-s", "--max-time", "10", _url(mgr, path)],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        raise RuntimeError(f"GET {path} failed: {r.stderr.strip()}")
    return json.loads(r.stdout)


def rest_post(mgr, cmd, params):
    payload = json.dumps(params)
    r = subprocess.run(
        [
            "curl", "-s", "--max-time", "10",
            "-X", "POST",
            "-H", "Content-Type: application/json",
            "-d", payload,
            _url(mgr, f"/cli-json/{cmd}"),
        ],
        capture_output=True, text=True,
    )
    return r.returncode, r.stdout[:300]


# ---------------------------------------------------------------------------
# Station management
# ---------------------------------------------------------------------------

# add_sta flags (from /home/lanforge/scripts/py-json/LANforge/add_sta.py)
_CREATE_ADMIN_DOWN = 0x1000000000
_WPA2_ENABLE       = 0x400
_USE_WPA3          = 0x10000000000
_USE_OWE           = 0x2000000000000

SECURITY_FLAGS = {
    "open": _CREATE_ADMIN_DOWN,
    "wpa2": _CREATE_ADMIN_DOWN | _WPA2_ENABLE,
    "wpa3": _CREATE_ADMIN_DOWN | _USE_WPA3,
    "owe":  _CREATE_ADMIN_DOWN | _USE_OWE,
}

PMF_MAP = {
    "open": 0,
    "wpa2": 1,
    "wpa3": 2,
    "owe":  2,
}

# set_port: current_flags=2147483648 clears admin-down; interest=75513858 enables dhcp+ifup
SET_PORT_CURRENT_FLAGS = 2147483648
SET_PORT_INTEREST      = 75513858


def list_stations(mgr, prefix):
    """Return list of station aliases that start with prefix."""
    try:
        data = rest_get(mgr, "/port/1/1/list")
    except Exception:
        return []
    names = []
    for item in data.get("interfaces", []):
        for _, pv in item.items():
            alias = pv.get("alias", "")
            if alias.startswith(prefix):
                names.append(alias)
    return names


def wait_until_ports_appear(mgr, names, timeout_s=60):
    """Poll until all named stations are non-phantom."""
    deadline = time.monotonic() + timeout_s
    remaining = set(names)
    while remaining and time.monotonic() < deadline:
        for name in list(remaining):
            try:
                data = rest_get(mgr, f"/port/1/1/{name}?fields=phantom")
                if not data.get("interface", {}).get("phantom", True):
                    remaining.discard(name)
            except Exception:
                pass
        if remaining:
            time.sleep(1)
    if remaining:
        print(f"  WARNING: {len(remaining)} station(s) still phantom after {timeout_s}s: {remaining}",
              file=sys.stderr)


def wait_until_ports_disappear(mgr, names, timeout_s=30):
    """Poll until all named stations are gone from port list."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        existing = set(list_stations(mgr, names[0][:6]) if names else [])
        if not any(n in existing for n in names):
            return
        time.sleep(1)


def delete_stations(mgr, prefix):
    old = list_stations(mgr, prefix)
    if old:
        # Admin-down first so wpa_supplicant sends deauth to AP, clearing its AID table.
        for name in old:
            rest_post(mgr, "set_port", {
                "shelf": 1, "resource": 1, "port": name,
                "current_flags": 2147483649,   # 0x80000001 = admin-down
                "interest":      SET_PORT_INTEREST,
            })
        time.sleep(3)   # give AP time to process deauth frames
        for name in old:
            rest_post(mgr, "rm_vlan", {"shelf": 1, "resource": 1, "port": name})
        wait_until_ports_disappear(mgr, old)
    return len(old)


def create_stations(mgr, radio, prefix, ssid, passwd, security, num):
    flags = SECURITY_FLAGS.get(security, SECURITY_FLAGS["open"])
    pmf   = PMF_MAP.get(security, 0)
    key   = passwd if security not in ("open", "owe") else "[BLANK]"
    names = [f"{prefix}{i:03d}" for i in range(1, num + 1)]
    errors = 0
    for name in names:
        rc, body = rest_post(mgr, "add_sta", {
            "shelf": 1, "resource": 1,
            "radio": radio,
            "sta_name": name,
            "ssid": ssid,
            "key": key,
            "flags": flags,
            "ieee80211w": pmf,
            "mac": "xx:xx:xx:xx:*:xx",
            "mode": 0,
            "rate": "DEFAULT",
        })
        if rc != 0:
            print(f"  ERROR creating {name}: rc={rc}", file=sys.stderr)
            errors += 1
        time.sleep(0.05)
    # wait for kernel interfaces to appear before admin-up
    print(f"      Waiting for {len(names)} station(s) to become non-phantom...")
    wait_until_ports_appear(mgr, names, timeout_s=60)
    return errors


def admin_up_stations(mgr, prefix, num):
    # Brief pause after ports appear so kernel interfaces are fully ready
    time.sleep(5)
    names = [f"{prefix}{i:03d}" for i in range(1, num + 1)]
    for name in names:
        rest_post(mgr, "set_port", {
            "shelf": 1, "resource": 1, "port": name,
            "current_flags": SET_PORT_CURRENT_FLAGS,
            "interest":      SET_PORT_INTEREST,
        })
        time.sleep(1.0)

    # Verify each station started scanning (ap field non-empty).
    # Repeat up to 3 times: wait 10s, find stations still idle, bounce them.
    for _bounce_round in range(3):
        time.sleep(10)
        still_idle = []
        for name in names:
            try:
                data = rest_get(mgr, f"/port/1/1/{name}?fields=ap")
                if data.get("interface", {}).get("ap", "") == "":
                    still_idle.append(name)
            except Exception:
                pass
        if not still_idle:
            break
        for name in still_idle:
            print(f"  BOUNCE[{_bounce_round+1}] {name}: ap empty, cycling down->up", flush=True)
            rest_post(mgr, "set_port", {
                "shelf": 1, "resource": 1, "port": name,
                "current_flags": 2147483649,   # 0x80000001 = admin-down
                "interest":      SET_PORT_INTEREST,
            })
            time.sleep(2)
            rest_post(mgr, "set_port", {
                "shelf": 1, "resource": 1, "port": name,
                "current_flags": SET_PORT_CURRENT_FLAGS,
                "interest":      SET_PORT_INTEREST,
            })
            time.sleep(0.5)


def get_port_fields(mgr, name):
    """Fetch ip, ap, 4way time, dhcp (ms), cx time for one station."""
    fields = "ip,ap,4way+time+(us),dhcp+(ms),cx+time+(us)"
    try:
        data = rest_get(mgr, f"/port/1/1/{name}?fields={fields}")
        return data.get("interface", {})
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# KPI poll loop
# ---------------------------------------------------------------------------

def poll_until_done(mgr, prefix, num, timeout_s):
    """
    Poll every second.  Record per-station:
      assoc_s  – seconds from t0 to first non-empty ap field
      ip_s     – seconds from t0 to first non-zero ip
      4way_us  – 4-way handshake time from LANforge (us)
      dhcp_ms  – DHCP time from LANforge (ms)
      cx_us    – total cx time from LANforge (us)

    Returns list of per-station dicts.
    """
    station_names = [f"{prefix}{i:03d}" for i in range(1, num + 1)]
    records = {name: {"assoc_s": None, "ip_s": None,
                      "4way_us": 0, "dhcp_ms": 0, "cx_us": 0}
               for name in station_names}
    done = set()
    t0 = time.monotonic()

    while True:
        elapsed = time.monotonic() - t0
        if elapsed > timeout_s:
            break

        for name in station_names:
            if name in done:
                continue
            iface = get_port_fields(mgr, name)
            ap  = iface.get("ap", "")
            ip  = iface.get("ip", "0.0.0.0")
            t   = time.monotonic() - t0

            if ap and records[name]["assoc_s"] is None:
                records[name]["assoc_s"] = round(t, 3)

            if ip and ip != "0.0.0.0" and records[name]["ip_s"] is None:
                records[name]["ip_s"] = round(t, 3)
                records[name]["4way_us"] = iface.get("4way time (us)", 0)
                records[name]["dhcp_ms"] = iface.get("dhcp (ms)", 0)
                records[name]["cx_us"]   = iface.get("cx time (us)", 0)
                done.add(name)

        if len(done) == num:
            break
        time.sleep(1)

    return [{"name": n, **records[n]} for n in station_names]


# ---------------------------------------------------------------------------
# KPI evaluation
# ---------------------------------------------------------------------------

def evaluate(records, max_connect_time_s, min_success_pct):
    total      = len(records)
    succeeded  = sum(1 for r in records if r["ip_s"] is not None)
    failed     = total - succeeded
    success_pct = (succeeded / total * 100) if total else 0

    connect_times = [r["ip_s"] for r in records if r["ip_s"] is not None]
    mean_ct = (sum(connect_times) / len(connect_times)) if connect_times else None
    max_ct  = max(connect_times) if connect_times else None

    kpi_assoc_ok = success_pct >= min_success_pct
    kpi_time_ok  = (mean_ct is not None) and (mean_ct <= max_connect_time_s)

    return {
        "total_stations":    total,
        "succeeded":         succeeded,
        "failed":            failed,
        "success_pct":       round(success_pct, 1),
        "mean_connect_time_s": round(mean_ct, 3) if mean_ct is not None else None,
        "max_connect_time_s":  round(max_ct,  3) if max_ct  is not None else None,
        "kpi_assoc_pass":    kpi_assoc_ok,
        "kpi_time_pass":     kpi_time_ok,
        "overall_pass":      kpi_assoc_ok and kpi_time_ok,
        "per_station":       records,
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def parse_args():
    p = argparse.ArgumentParser(description="LANforge station connect-time KPI")
    p.add_argument("--mgr",              required=True)
    p.add_argument("--radio",            required=True)
    p.add_argument("--ssid",             required=True)
    p.add_argument("--passwd",           default="[BLANK]")
    p.add_argument("--security",         required=True,
                   choices=["open", "wpa2", "wpa3", "owe"])
    p.add_argument("--num_stations",     type=int, default=10)
    p.add_argument("--timeout",          type=int, default=120,
                   help="Seconds to wait for all stations to get IP")
    p.add_argument("--result_json",      default="/tmp/lf_kpi_result.json")
    p.add_argument("--max_connect_time_s", type=float, default=2.0,
                   help="KPI: mean connect time must be <= this value")
    p.add_argument("--min_success_pct",  type=float, default=100.0,
                   help="KPI: association success % must be >= this value")
    p.add_argument("--sta_prefix",       default="musSta")
    return p.parse_args()


def main():
    args = parse_args()

    if args.security not in SECURITY_FLAGS:
        print(f"Unsupported security: {args.security}", file=sys.stderr)
        sys.exit(2)

    prefix = f"{args.sta_prefix}{args.radio[-1]}_"

    print(f"[1/4] Cleaning up old stations with prefix '{prefix}'...")
    removed = delete_stations(args.mgr, prefix)
    print(f"      Removed {removed} old station(s).")

    print(f"[2/4] Creating {args.num_stations} stations on {args.radio} "
          f"({args.security} / {args.ssid})...")
    errs = create_stations(
        args.mgr, args.radio, prefix,
        args.ssid, args.passwd, args.security, args.num_stations,
    )
    if errs:
        print(f"      WARNING: {errs} station(s) failed to create.", file=sys.stderr)

    print("[3/4] Admin-up all stations and starting connect-time poll...")
    admin_up_stations(args.mgr, prefix, args.num_stations)
    t_start = time.monotonic()
    records = poll_until_done(args.mgr, prefix, args.num_stations, args.timeout)
    elapsed = time.monotonic() - t_start
    print(f"      Poll finished in {elapsed:.1f}s.")

    print("[4/4] Evaluating KPIs...")
    result = evaluate(records, args.max_connect_time_s, args.min_success_pct)
    result["config"] = {
        "mgr":               args.mgr,
        "radio":             args.radio,
        "ssid":              args.ssid,
        "security":          args.security,
        "num_stations":      args.num_stations,
        "max_connect_time_s": args.max_connect_time_s,
        "min_success_pct":   args.min_success_pct,
    }

    with open(args.result_json, "w") as f:
        json.dump(result, f, indent=2)

    # One-line summary
    status = "PASS" if result["overall_pass"] else "FAIL"
    print(
        f"\n{status} | {result['succeeded']}/{result['total_stations']} associated "
        f"({result['success_pct']}%) | "
        f"mean_connect={result['mean_connect_time_s']}s | "
        f"max_connect={result['max_connect_time_s']}s"
    )
    print(f"Result JSON: {args.result_json}")

    sys.exit(0 if result["overall_pass"] else 1)


if __name__ == "__main__":
    main()
