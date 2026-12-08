# sw8-mgmt `protocol_tests`：架構 + 生命週期 + mus-mgmt 改善建議

- 基準版本：sw8-mgmt `master` @ `3ff7a7f2`（`git rev-parse HEAD` 已核對）
- 架構圖（元件與出處，使用者製作）：`sw8-mgmt/docs/protocol-tests.architecture.html`
- 流程圖（setup/teardown 順序）：`mus-mgmt/docs/sw8-protocol-tests-flow.html`
- 行號皆指 sw8-mgmt 原始碼；「已確認」= 讀碼確認，**未實機執行**

---

## 1. 一句話

**YAML 描述設備與接線 → session fixture 連上所有設備 → 測試只透過 `topo.dutN` / `topo.tg` 操作 → marker 宣告需要幾台 DUT → 每個測試檔結束自動還原。**
測試本體不碰連線、不碰清理。

---

## 2. 架構：兩條控制面

```
make test ─► pytest(rootdir=protocol_tests) ─► Test cases ─► fixtures(topo / duts_marker / init_tg)
                                                   │
        ┌──────────────── 控制 DUT ────────────────┤──────────────── 打流量 ───────────────┐
        ▼                                          │                                        ▼
  Dut (apis/sonic/device.py)                       │                  Flow(Scapy 封包) + start_traffic()
   add/remove/update/show_*                        │                                        │
        ▼                                          │                                        ▼
  Handler chain  CLI → VTYSH → JSON                │                  TrafficGenerator (snappi client)
   (@not_implemented 沒實作就往下傳)               │                                        │
        ▼                                          │                                        ▼
  AdHoc (Ansible TaskQueueManager) ── SSH ──► SONiC DUTs ◄── 封包 ── IXIA chassis ◄─ snappi REST
                                                   ▼
                                           Allure results (report/)
```

| 元件 | 做什麼 | 出處 |
|---|---|---|
| `make test` | 設 ROOTDIR=protocol_tests，跑 pytest，帶 `--environment=$(ENV)` | `Makefile:26-46`、`pytest.ini:1-7` |
| Test cases | `pytestmark` 宣告 `duts(nduts, disable_features)`；用 `topo` 建型別物件、呼叫 `dutN.add/update/show_*`、`allure.step` 內 assert | `protocol_tests/README.md`、各 `test_*.py` |
| fixtures | `topo`(session)、`duts_marker`(module)、`init_tg`(module)、`check_dut_env`(session) | `protocol_tests/conftest.py:69-192`、`apis/fixtures.py:157-162` |
| `environments/*.yml` | Ansible inventory：SSH 帳密、TG、tacacs/ntp、每台 DUT 的 `port_map` | `protocol_tests/environments/dut24_23_22.yml` |
| AdHoc | 包 Ansible，`run(hosts,'shell',cmd)` | `apis/ansible/ansible.py:42-118` |
| SONiC types | VLAN/INTERFACE/ACL_RULE…，記錄 `unsaved_changes`，`Dut.update` 轉成 `set_<type>_<attr>` | `apis/sonic/types/abstract_type.py:20-86` |
| `Dut` | 設備門面：由 `--handler_chain` 串 handler，port 名稱(p101)對應板子埠 | `apis/sonic/device.py:35-99, 147-213` |
| Handler chain | `BaseHandler` 方法用 `@not_implemented`：本 handler 沒實作就丟給 `_next_handler`，鏈尾才 raise | `apis/sonic/handlers/base_handler.py:4-24` |
| `start_traffic()` | 清 ACL/counter（可選 FDB）→ 有 BGP/LAG 先 stop protocol → 開流量 → 等開始/結束 | `protocol_tests/utils.py:6-44` |
| Flow / TrafficGenerator | Scapy 封包 → snappi 封包 → `set_config`；統計、capture | `apis/traffic_generator/*.py` |

### 設備與接線（YAML 的重點）
- `hosts.dutN.vars.port_map`：`p101: {index: 45, peer: pg101}` → **DUT 埠 ↔ IXIA 埠或另一台 DUT 埠**。
- 測試用名稱取埠（`topo.dut1.p101.name`），不寫死介面 → **換機台只換 YAML**。
- 每台 DUT 另有 `telnet_server/telnet_port`（console），SSH 掛了可救援。

---

## 3. 生命週期（Setup / Teardown）

```
SESSION  topo                      protocol_tests/conftest.py:100-130
 │ SETUP   建 Dut → _init_dut(全部 factory_reset，等 is_ready) → 建 TG → 讀 ntp/tacacs
 │         check_dut_env(:134)：各 DUT 版本不一致就 raise，寫 Allure environment
 │ TEARDOWN tg.teardown()（stop_all → 清空 IXIA config → 移除 session）   :127-130
 │
 ├─ MODULE  duts_marker (autouse)  :69-96
 │    SETUP   取 topo.dut1..N（不足 skip）→ _disable_feature（如 lldp）
 │    TEARDOWN _init_dut(factory_reset)；最後一個檔案、或 --skip_dut_init 不做
 │
 ├─ MODULE  init_tg (autouse)  apis/fixtures.py:157-162
 │    SETUP   tg.clear_all() + 所有 TG 埠 link up
 │
 └─ FUNCTION ixnetwork_marker：標 @ixnetwork 但 TG 非 ixnetwork → skip
    test_a → test_b → test_c …（同檔共用狀態、依序執行）
```

| 動作 | 實作 |
|---|---|
| DUT 還原 | `Dut.factory_reset()`（`device.py:294`）：刪 syslog → 刪模板 → `config reload -y config_db.json.default` |
| 就緒判斷 | `is_ready = is_monit_ready() and is_container_ready()`（`device.py:375`）；`wait_for(interval=15, timeout=600)` |
| 旗標 | `--skip_dut_init`、`--skip_tg_init`、`--skip_tg_teardown`、`--preempt_tg_ports`、`--handler_chain` |

### 設計取捨
1. **還原粒度 = 檔案(module)，不是單一 test**：同檔內 `test_a`（建 VLAN）→ `test_b`（打流量）是有順序依賴的；省掉每個 test 都 reset 的數分鐘。
2. **marker 即契約**：`duts(nduts=1, disable_features=[...])` 同時決定要幾台與測前關什麼；`--strict-markers` 防拼錯。
3. **DUT 與 TG 分離**：兩條控制面互不依賴，所以才有 `--skip_dut_init` / `--skip_tg_init` 可獨立關掉。
4. **Handler chain**：同一個 `dut.add(vlan)`，優先走 CLI，CLI 沒實作才落到 VTYSH、JSON；新增設定方式不用改測試。

### 已確認的問題（讀碼確認，未實機）
| # | 位置 | 問題 |
|---|---|---|
| 1 | `conftest.py:101` + `fixtures.py:157-162` | `--skip_tg_init` 時 `topo["tg"]=None`；`init_tg` 用 `hasattr(topo,"tg")` 判斷，`AttrDict.__getattr__` 只看 key 是否存在 → True → 對 `None` 呼叫 `clear_all()` → **AttributeError**。README 宣稱支援此旗標。 |
| 2 | `conftest.py:34-43` | `_disable_feature` 在迴圈內 `lambda: dut.is_feature_stopped(feature)`，**late binding**：迴圈結束後所有 lambda 都指向最後一個 dut/feature，多 DUT 或多 feature 只檢查最後一組。 |
| 3 | `utils.py:wait_for`(`functions.py:9`) | 用 `multiprocessing.Process` 跑輪詢再 `join(timeout)`，逾時才 `kill`；較重、難除錯、子行程內例外不會傳回。 |

---

## 4. mus-mgmt 現況對照

| 面向 | sw8 protocol_tests | mus-mgmt（wifi_qualification_tests） |
|---|---|---|
| 設備描述 | YAML：hosts + port_map + TG | YAML：`dut_system` + `lanforge:`（已有 `create_dut` 工廠，**優於 sw8**） |
| 設備層 | `Dut` + **handler chain** + **型別物件** + AdHoc | `OpenWrtDut` 只有 `shell`（109 行），無 handler、無型別物件 |
| 測試儀 | `TrafficGenerator` 單一類別（`topo.tg`） | `LANforgeRunner`(SSH py-script) 與 `LanforgeClient`(REST) **兩套並存** |
| Session 流程 | topo → reset → TG init | topo → `dut_ready`(SSH 健康檢查) → `lanforge`(SSH 檢查 + sanitize) |
| 每 test 清理 | 無（module 級） | `lf_cleanup_per_test`：沖 DHCP lease + **`wifi restart`** + LANforge sanitize |
| Teardown | module 還原 DUT；session 收 TG | **LANforge 無 session teardown**；DUT 還原在 `on_board_runner`（always/on-success/never） |
| conftest | ~270 行，邏輯在 `apis/` | **417 行**，Runner、KPI、SSH 指令都在裡面 |

問題清單：
1. 每個 test 前 `wifi restart`：慢，且先前實測 OWE 場景 `wifi reload` 會讓 DUT 重開機約 2 分鐘。
2. SSH 指令在 conftest 複製 6 次以上。
3. LANforge 兩條路徑，KPI 判定與 REST 結果不同源。
4. `root@{dut_host}`、`next(iter(adhoc.hosts))` 寫死 → 只支援單 DUT。
5. LANforge 只在開頭清，中途中斷會殘留 station / CX。

---

## 5. 改善建議（另一版）

目標：**沿用 sw8 的「YAML + fixture 管生命週期 + 測試只用 topo」，補上 mus-mgmt 缺的設備層，並修掉上面問題。**

### 5.1 目錄
```
mus-mgmt/apis/
├─ dut/        base.py openwrt.py factory.py   # 補 is_ready() / restore() / wifi_reload()
│  └─ handlers/   uci.py  ubus.py  shell.py    # ★仿 sw8 handler chain（OpenWrt 版）
├─ lanforge/   client.py  kpi.py               # ★唯一測試儀入口（REST）+ cleanup()/teardown()
├─ ssh.py                                      # ★統一 ssh/scp 包裝
└─ fixtures.py                                 # ★共用 fixture 搬出 conftest
```

### 5.2 Fixture 分層（對應 sw8）
```
session  topo        → {dut1: OpenWrtDut, lf: LanforgeClient}
session  dut_ready   → wait_for_ssh + is_ready()
session  lanforge    → setup: sanitize ；★teardown: sanitize（pass/fail 皆做）
module   duts_marker → @pytest.mark.duts(nduts=1, restore="on-success")；teardown: DUT 還原
function lf_clean    → 只清 LANforge station + DHCP lease（★不再 wifi restart）
```

### 5.3 依價值排序的改動
1. `lanforge` fixture 加 `yield` + teardown。
2. 移除 per-test `wifi restart`；需要時才 `restore()`（失敗後，或 case 宣告 `needs_clean_radio`）。
3. 新增 `apis/ssh.py`，取代 conftest 內 6+ 處 SSH。
4. LANforge 單一路徑：以 REST 為主；Candela KPI 類才留 py-script；KPI 判定移到 `kpi.py`。
5. 多 DUT：`dut_ssh` 由 `topo.dutN.ipaddr` 取得。
6. DUT 補能力：`is_ready()`、`restore()`（還原基線 SSID/加密）、`save/load_config()`。
7. **（新）OpenWrt handler chain**：`uci → ubus → shell`，沿用 `@not_implemented` fallthrough；測試寫 `dut.set_ssid(...)`，不寫 shell 字串。
8. marker 契約化：`restore="always|on-success|never"` 取代全域 `--restore-mode`，粒度對齊 sw8 的 module 級。
9. conftest 瘦身到 <100 行。
10. **不要照抄**上面 §3 的三個問題（尤其 `hasattr` 判斷 TG 與 lambda late binding）。

### 5.4 實作順序
`(3) ssh.py` → `(1)(2) teardown/清理` → `(4) LANforge 單一路徑` → `(6)(8) DUT 能力 + marker` → `(7) handler chain` → `(9) 瘦身`。
每步用 `pytest test_1_3_security_modes.py --environment dut106` 驗證不退化（目前基線：case 1–4 PASS、5 SKIP、6 OWE 為 DUT 韌體問題）。

### 5.5 注意
mus-mgmt 的重構已分三個 commit 推上 `origin/main`（`e456f0a`、`5901ea5`、`cc2904e`）。後續改动建議繼續用同樣的粒度：一個可驗證的行為變化一個 commit，每個 commit 都附 dut106 上的實測結果。

---

## 6. 實作進度（2026-12-07）

| §5.3 項目 | 狀態 | commit |
|---|---|---|
| (1) `lanforge` fixture 加 teardown | 完成 | `e456f0a` |
| (2) 移除 per-test `wifi restart` | 完成（並發現原本的 DUT 清理因 `root@dut1` 無法解析而從未執行） | `e456f0a` |
| (3) `apis/ssh.py` 統一 SSH | 完成 | `e456f0a` |
| (4) KPI 判定移到 `apis/lanforge/kpi.py` | 完成（runner 也一併搬出 conftest） | `5901ea5` |
| (6) DUT 補 `is_ready()` / snapshot | 完成（`snapshot_wireless` / `restore_wireless` / `load_wireless_config`） | `cc2904e` |
| (5) 多 DUT | 未做 |
| (7) OpenWrt handler chain | 未做 |
| (8) marker 契約取代 `--restore-mode` | 未做 |
| (9) conftest < 100 行 | 部分（417 → 214） |

驗證基準：`case-1-open`、`case-2-wpa2-psk`、`case-4-wpa2-wpa3-transition` 在 dut106 通過。
DUT 現況：SSID 為 `AP_MTK_2G/5G/6G`，三頻 `sae-compat`；`ct_MTK7999_dut.json` 已對齊。
