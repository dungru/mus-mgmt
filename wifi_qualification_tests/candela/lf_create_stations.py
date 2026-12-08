#!/usr/bin/env python3
"""
Create 32 virtual stations per band via LANforge CLI-JSON API (curl-based).
No pandas dependency.

  wiphy0 (2.4G): sta2g001..sta2g032  WPA2  AP_MTK_2G
  wiphy1 (5G):   sta5g001..sta5g032  WPA2  AP_MTK_5G
  wiphy2 (6G):   sta6g001..sta6g032  WPA3  AP_MTK_6G
"""
import json, subprocess, sys, time

MGR = "http://localhost:8080"
SHELF = 1
RESOURCE = 1

FLAG_DHCP = 0x10
FLAG_WPA2 = 0x400
FLAG_WPA3 = 0x800

BANDS = [
    dict(radio="wiphy0", prefix="sta2g", ssid="AP_MTK_2G",
         passwd="12345678", flags=FLAG_WPA2|FLAG_DHCP, pmf=1, count=32),
    dict(radio="wiphy1", prefix="sta5g", ssid="AP_MTK_5G",
         passwd="12345678", flags=FLAG_WPA2|FLAG_DHCP, pmf=1, count=32),
    dict(radio="wiphy2", prefix="sta6g", ssid="AP_MTK_6G",
         passwd="12345678", flags=FLAG_WPA3|FLAG_DHCP, pmf=2, count=32),
]


def curl_get(path):
    r = subprocess.run(["curl", "-s", f"{MGR}/{path}"],
                       capture_output=True, text=True, timeout=15)
    return json.loads(r.stdout)


def curl_post(cmd, params):
    payload = json.dumps(params)
    r = subprocess.run(
        ["curl", "-s", "-X", "POST", "-H", "Content-Type: application/json",
         "-d", payload, f"{MGR}/cli-json/{cmd}"],
        capture_output=True, text=True, timeout=15)
    return r.returncode, r.stdout[:200]


def existing_test_stations():
    d = curl_get("port/1/1/list")
    names = []
    for item in d.get("interfaces", []):
        for _, pv in item.items():
            a = pv.get("alias", "")
            if a.startswith(("sta2g", "sta5g", "sta6g")):
                names.append(a)
    return names


# ── Step 1: clean ───────────────────────────────────────────────────────────
print("Step 1: Remove old sta2g/sta5g/sta6g...")
old = existing_test_stations()
for name in old:
    rc, body = curl_post("rm_vlan", {"shelf": SHELF, "resource": RESOURCE, "port": name})
    print(f"  deleted {name}")
if old:
    time.sleep(2)
else:
    print("  (none found)")

# ── Step 2: create ──────────────────────────────────────────────────────────
print()
print("Step 2: Create 32 stations per band...")
for band in BANDS:
    radio, prefix, ssid   = band["radio"], band["prefix"], band["ssid"]
    passwd, flags, pmf, n = band["passwd"], band["flags"], band["pmf"], band["count"]
    sec = "WPA3" if (flags & FLAG_WPA3) else "WPA2"
    print(f"\n  [{radio}] {prefix}001..{prefix}{n:03d}  SSID={ssid}  {sec}  PMF={pmf}")
    errs = 0
    for i in range(1, n + 1):
        sta = f"{prefix}{i:03d}"
        rc, body = curl_post("add_sta", {
            "shelf": SHELF, "resource": RESOURCE,
            "radio": radio, "sta_name": sta,
            "ssid": ssid, "key": passwd,
            "flags": flags, "ieee80211w": pmf, "mode": 0,
        })
        if rc != 0:
            print(f"\n    ERROR {sta}: rc={rc} {body}")
            errs += 1
        else:
            sys.stdout.write(f"\r    {sta} ({i}/{n})  ")
            sys.stdout.flush()
    print(f"\n  Done ({errs} errors)")

# ── Step 3: admin-up ────────────────────────────────────────────────────────
print()
print("Step 3: Wait 3s then admin-up all stations...")
time.sleep(3)
for band in BANDS:
    prefix, n = band["prefix"], band["count"]
    for i in range(1, n + 1):
        sta = f"{prefix}{i:03d}"
        curl_post("set_port", {
            "shelf": SHELF, "resource": RESOURCE, "port": sta,
            "cmd_flags": 0x1, "interest": 0x2,
        })
    print(f"  [{band['radio']}] {prefix}001..{prefix}{n:03d} admin-up sent")

print()
print("All done! 96 stations created (32 x 2.4G/5G/6G)")
print("Check after ~30s:")
print("  curl -s 'http://localhost:8080/port/1/1/sta2g001' | python3 -m json.tool | grep -E 'ssid|ap |ip|security'")
