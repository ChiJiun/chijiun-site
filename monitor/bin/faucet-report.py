#!/usr/bin/env python3
"""Faucet 領取狀況與收款地址餘額：給服務盤點（services.json 的 faucets 欄位）、總覽頁與看門狗用。

由 chijiun-faucet-report.timer 每 5 分鐘執行一次，全程唯讀，不會觸發任何 faucet 排程：
1. 各 faucet 排程最近一次執行的時間與結果：`systemctl show`（不需要額外權限）。
2. Celo：/var/lib/celo-faucet/last-success 只在整批成功時才會寫，用它的修改時間當「最近一次全部成功」。
3. 領取筆數（Celo 幾/10、Google 幾筆、歸集幾筆）與近 7 天每日成功筆數：讀 systemd journal。
   來源二選一（都要使用者同意才會啟用）：root 在 ExecStartPre 只匯出 3 個 faucet 單元的 journal 到
   $RUNTIME_DIRECTORY/journal.json（優先），或服務加 systemd-journal 群組直接 journalctl。
   兩者都沒有時這部分顯示「需要權限」，其餘照常。
4. 收款地址（/etc/celo-faucet-beneficiary，公開地址）在 Celo Sepolia 與 Ethereum Sepolia 的餘額：
   每小時用公開 RPC 查一次，快照存在 $STATE_DIRECTORY/faucet-balances.json（保留 8 天），
   算出「近 24 小時／近 7 天的餘額變化」。查不到就顯示查不到，不拿舊值冒充。

不讀任何金鑰或 .env：單元檔設 ProtectHome=yes，連 /home 都看不到。輸出不含完整地址（只留頭尾）。

環境變數（測試用）：BENEFICIARY_FILE、CELO_STATE_DIR、GOOGLE_STATE_DIR。
"""
import calendar
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal

TZ = timezone(timedelta(hours=8))   # 每日筆數以台北時間的日期計算
HOUR, DAY = 3600, 86400
BENEFICIARY_FILE = os.environ.get("BENEFICIARY_FILE", "/etc/celo-faucet-beneficiary")
CELO_STATE_DIR = os.environ.get("CELO_STATE_DIR", "/var/lib/celo-faucet")
GOOGLE_STATE_DIR = os.environ.get("GOOGLE_STATE_DIR", "/var/lib/google-sepolia-claim")
ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")
HEX = re.compile(r"^0x[0-9a-fA-F]{1,64}$")
RPC_TIMEOUT = 8                 # 單一 RPC 呼叫的上限
RPC_BUDGET = 20                 # 這次執行查餘額「合計」最多花的秒數（含 DNS；兩條鏈平行查）
RUN_BUDGET = 40                 # 整次執行的預算；單元檔 TimeoutStartSec=50，留 10 秒給寫檔與 ExecStartPost
SNAPSHOT_EVERY = 55 * 60        # 每小時查一次餘額（timer 每 5 分鐘，55 分鐘留一點誤差）
SNAPSHOT_KEEP = 8 * DAY
JOURNAL_DAYS = 8
# 由 root 只匯出 3 個 faucet 單元 journal 的檔案（單元檔的 ExecStartPre，預設「沒有」啟用，要使用者同意）。
# 存在而且夠新就優先用它；否則直接 journalctl（沒有權限就降級，只顯示執行時間與結果）。
JOURNAL_EXPORT_NAME = "journal.json"
JOURNAL_EXPORT_MAX_AGE = 15 * 60
JOURNAL_EXPORT_MAX_SIZE = 64 * 1024 * 1024
RUN_GAP = 5 * 60                # 沒有 invocation ID 的訊息：跟前一則相差超過 5 分鐘才算新的一次執行
# （這些排程一次執行最多幾分鐘、每天才跑一次，5 分鐘足以分開兩次執行，又不會把同一次切成兩段）

# 要追蹤的排程。period 是預期的執行間隔；超過 period + grace 沒執行就算「沒有按時執行」。
FAUCETS = [
    {"key": "celo", "unit": "celo-faucet.service", "title": "Celo 測試幣每日領取", "kind": "claim",
     "schedule": "每天 09:00（台北）", "period": DAY, "grace": 2 * HOUR, "expected": 10},
    {"key": "google", "unit": "google-sepolia-claim.service", "title": "Google faucet 領取 Sepolia ETH", "kind": "claim",
     "schedule": "每天 14:30（台北）", "period": DAY, "grace": 2 * HOUR, "expected": 1},
    {"key": "sweep", "unit": "ethereum-sepolia-sweep.service", "title": "Ethereum Sepolia 歸集到收款地址", "kind": "sweep",
     "schedule": "每天 09:25（台北）", "period": DAY, "grace": 2 * HOUR, "expected": None},
    {"key": "celo-check", "unit": "celo-faucet-watchdog.service", "title": "Celo faucet 完成檢查", "kind": "check",
     "schedule": "每 5 分鐘", "period": 5 * 60, "grace": 15 * 60, "expected": None},
    {"key": "auth-check", "unit": "faucet-auth-watchdog.service", "title": "faucet 憑證檢查", "kind": "check",
     "schedule": "每 5 分鐘", "period": 5 * 60, "grace": 15 * 60, "expected": None},
]

# 公開 RPC（不用使用者自己的 RPC 設定，那在含金鑰的 .env 裡）。chain_id 不符就當成查不到。
CHAINS = [
    {"key": "celo-sepolia", "label": "Celo Sepolia", "symbol": "CELO", "chain_id": 11142220,
     "rpc": ["https://forno.celo-sepolia.celo-testnet.org", "https://celo-sepolia.drpc.org"]},
    {"key": "eth-sepolia", "label": "Ethereum Sepolia", "symbol": "ETH", "chain_id": 11155111,
     "rpc": ["https://ethereum-sepolia-rpc.publicnode.com", "https://1rpc.io/sepolia"]},
]


# ---------- 收款地址 ----------
def read_beneficiary(path=BENEFICIARY_FILE):
    """只取 CELO_FAUCET_BENEFICIARY=0x… 這一行，格式不對就回傳 None。"""
    try:
        with open(path, encoding="utf-8") as f:
            for line in f.read(4096).splitlines():
                k, _, v = line.partition("=")
                if k.strip() == "CELO_FAUCET_BENEFICIARY" and ADDRESS.match(v.strip().strip('"')):
                    return v.strip().strip('"')
    except (OSError, UnicodeDecodeError):
        pass
    return None


def short(addr):
    return f"{addr[:6]}…{addr[-4:]}" if addr else None


# ---------- systemctl ----------
def run(cmd, timeout=15):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)


def parse_show(text):
    """systemctl show 多個單元的輸出（以空行分隔）→ {Id: {屬性: 值}}。"""
    out, cur = {}, {}
    for line in (text or "").splitlines() + [""]:
        if not line.strip():
            if cur.get("Id"):
                out[cur["Id"]] = cur
            cur = {}
            continue
        k, sep, v = line.partition("=")
        if sep:
            cur[k] = v
    return out


def unix_ts(value):
    """`@1796346005`（--timestamp=unix）或 `Fri 2026-12-04 01:00:05 UTC` → epoch 秒；空的回傳 None。"""
    v = (value or "").strip()
    if v.startswith("@") and v[1:].isdigit():
        return int(v[1:]) or None
    m = re.match(r"^\w{3} (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) UTC$", v)
    if m:
        return calendar.timegm(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
    return None


def boot_time(now, path="/proc/uptime"):
    """開機時間（epoch 秒）；讀不到回傳 None。"""
    try:
        with open(path, encoding="ascii") as f:
            return round(now - float(f.read(64).split()[0]))
    except (OSError, ValueError, IndexError):
        return None


def collect_units(timeout=10):
    units = [f["unit"] for f in FAUCETS]
    timers = [u.replace(".service", ".timer") for u in units]
    props = "Id,LoadState,ActiveState,Result,ExecMainStartTimestamp,ExecMainExitTimestamp,ExecMainStatus,LastTriggerUSec"
    try:
        p = run(["systemctl", "show", "--timestamp=unix", "-p", props] + units + timers, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        return None, f"無法執行 systemctl：{type(e).__name__}"
    if p.returncode != 0:
        return None, "systemctl show 失敗"
    return parse_show(p.stdout), None


# ---------- journal ----------
CELO_CLAIM = re.compile(r"\bIndex (\d+) claim confirmed: 0x[0-9a-fA-F]+")
CELO_FAIL = re.compile(r"\bBatch incomplete: (\d+)/(\d+)")
CELO_AUTH = re.compile(r"\bFaucet HTTP 401\b")     # Celo faucet 的 API key 失效（faucet-auth-watchdog 用同一個字樣判斷）
GOOGLE_OK = re.compile(r"\bGoogle Faucet confirmed (\d+) claim\(s\)")
GOOGLE_DONE = re.compile(r"\bGoogle Faucet already attempted today\b")
AUTH = re.compile(r"\bFAUCET_AUTH_REQUIRED\b")
SWEEP_OK = re.compile(r"\bIndex (\d+): confirmed 0x[0-9a-fA-F]+")
SWEEP_SKIP = re.compile(r"\bIndex (\d+): no ETH above gas cost\b")
# journalctl 讀不到別人的日誌時，可能結束碼是 0、只在 stderr 提示（例如只看得到自己的日誌）
NO_PERMISSION = ("insufficient permissions", "not seeing messages from other users", "Hint: You are currently not seeing")


def read_journal(unit, since_days=JOURNAL_DAYS, timeout=20):
    """回傳 (entries 或 None, 錯誤)。entries 是 [(epoch 秒, invocation id, 訊息)]。沒有權限時 entries 是 None。"""
    try:
        p = run(["journalctl", "-u", unit, "--since", f"-{since_days}d", "-o", "json", "--no-pager",
                 "--output-fields=MESSAGE,_SYSTEMD_INVOCATION_ID,INVOCATION_ID"], timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        return None, f"無法執行 journalctl：{type(e).__name__}"
    head = (p.stderr or "") + (p.stdout or "")[:300]
    if any(s in head for s in NO_PERMISSION) or (p.returncode != 0 and not p.stdout):
        return None, "沒有讀取系統日誌的權限"
    return parse_journal_json(p.stdout), None


def read_journal_export(path, now):
    """讀 root 匯出的 journal 檔（若有啟用）。不存在、太舊或太大回傳 None。"""
    try:
        st = os.stat(path)
        if now - st.st_mtime > JOURNAL_EXPORT_MAX_AGE or st.st_size > JOURNAL_EXPORT_MAX_SIZE:
            return None
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def parse_journal_json(text, unit=None):
    """journalctl -o json 的輸出 → [(epoch 秒, invocation id, 訊息)]。給了 unit 就只留那個單元的訊息（匯出檔含多個單元）。"""
    entries = []
    for line in (text or "").splitlines()[:200_000]:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        if unit is not None and e.get("_SYSTEMD_UNIT") != unit:
            continue
        msg = e.get("MESSAGE")
        if isinstance(msg, list):           # 非 UTF-8 的訊息 journalctl 會給位元組陣列；混了別的東西就整筆丟掉
            if not all(isinstance(x, int) and not isinstance(x, bool) and 0 <= x < 256 for x in msg):
                continue
            msg = bytes(msg).decode("utf-8", "replace")
        if not isinstance(msg, str):
            continue
        try:
            ts = int(e.get("__REALTIME_TIMESTAMP", "0")) // 1_000_000
        except (TypeError, ValueError):
            continue
        inv = e.get("_SYSTEMD_INVOCATION_ID") or e.get("INVOCATION_ID") or ""
        entries.append((ts, str(inv)[:64], msg[:2000]))
    return entries


def summarize_runs(key, entries):
    """依 invocation 分組，回傳每次執行的摘要 [{t, ok, outcome}]（時間由舊到新）。

    outcome：成功／部分成功／失敗／已領過／需要登入；ok 是這次「成功領取（或歸集）」的筆數。
    """
    runs, last_ts, group = {}, None, 0
    for ts, inv, msg in sorted(entries, key=lambda e: e[0]):
        if not inv:
            # 沒有 invocation ID：依時間滑動分組，跟上一則沒有 ID 的訊息相差超過 RUN_GAP 才算新的一次執行
            if last_ts is None or ts - last_ts > RUN_GAP:
                group += 1
            last_ts = ts
            inv = f"g{group}"
        r = runs.setdefault(inv, {"t": ts, "msgs": []})
        r["t"] = min(r["t"], ts)
        r["msgs"].append(msg)
    out = []
    for r in sorted(runs.values(), key=lambda r: r["t"]):
        text = "\n".join(r["msgs"])
        ok, outcome = 0, None
        if AUTH.search(text) or (key == "celo" and CELO_AUTH.search(text)):
            outcome = "需要登入"
        if key == "celo":
            ok = len(set(CELO_CLAIM.findall(text)))
            if outcome is None:
                outcome = "失敗" if CELO_FAIL.search(text) else ("成功" if ok else None)
                if outcome == "失敗" and ok:
                    outcome = "部分成功"
        elif key == "google":
            m = GOOGLE_OK.findall(text)
            ok = sum(int(x) for x in m)
            if outcome is None:
                outcome = "成功" if m else ("已領過" if GOOGLE_DONE.search(text) else None)
        elif key == "sweep":
            ok = len(set(SWEEP_OK.findall(text)))
            if outcome is None and (ok or SWEEP_SKIP.search(text)):
                outcome = "成功"
        if outcome is None:
            continue            # 看不出結果的（例如只有啟動訊息）不算一次執行
        out.append({"t": r["t"], "ok": ok, "outcome": outcome})
    return out


def daily_counts(runs, now, days=7):
    """近 days 天（台北日期，含今天）每天的成功筆數；沒有執行的日子是 0。"""
    today = datetime.fromtimestamp(now, TZ).date()
    dates = [(today - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
    counts = dict.fromkeys(dates, 0)
    for r in runs:
        d = datetime.fromtimestamp(r["t"], TZ).date().isoformat()
        if d in counts:
            counts[d] += r["ok"]
    return [{"date": d, "ok": counts[d]} for d in dates]


# ---------- 判斷 ----------
OUTCOME_LABEL = {"success": "成功", "exit-code": "失敗", "signal": "失敗（被中止）", "timeout": "逾時",
                 "core-dump": "失敗（當掉）", "watchdog": "失敗（逾時）", "start-limit-hit": "失敗（重試太多次）"}


def judge(f, show, now, runs, journal_ok, celo_success, boot=None):
    """回傳一個 faucet 的摘要 dict。

    status：ok／warn／bad。bad 只用在「排程不會／沒有按時執行」：
    - 超過 period + grace 沒有執行；
    - 完全沒有執行紀錄（重開機會清掉），而且開機已超過 period + grace（boot 是開機時間，讀不到就只標注意）；
    - 對應的 timer 不存在或沒有啟用（timer 停了，服務本身永遠不會失敗，既有的「服務異常」抓不到）。
    執行失敗交給既有的 systemd 服務異常通知，這裡只標注意。
    """
    svc = show.get(f["unit"]) or {}
    timer = show.get(f["unit"].replace(".service", ".timer")) or {}
    last_run = unix_ts(svc.get("ExecMainStartTimestamp")) or unix_ts(timer.get("LastTriggerUSec"))
    last_exit = unix_ts(svc.get("ExecMainExitTimestamp"))
    result = svc.get("Result") or ""
    item = {"key": f["key"], "unit": f["unit"], "title": f["title"], "kind": f["kind"], "schedule": f["schedule"],
            "last_run": last_run, "last_exit": last_exit, "result": result or None,
            # 沒有執行紀錄時 systemd 的 Result 仍是預設的 success，不能拿來說「成功」
            "outcome": (OUTCOME_LABEL.get(result, "未知") if result else "未知") if last_run else "未知",
            "claimed": None, "expected": f["expected"], "last_success": None, "daily": None,
            "status": "ok", "note": ""}
    if f["key"] == "celo":
        item["last_success"] = celo_success
    last = runs[-1] if runs else None
    if journal_ok and f["kind"] in ("claim", "sweep"):
        item["daily"] = daily_counts(runs, now)
        if last and last_run and abs(last["t"] - last_run) < 6 * HOUR:   # journal 的最後一次就是 systemd 的最後一次
            item["outcome"], item["claimed"] = last["outcome"], last["ok"]
    notes = []
    limit = f["period"] + f["grace"]
    timer_bad = None
    if show:   # systemctl show 讀不到時（show 是空的）不判斷 timer，避免誤報
        if timer.get("LoadState") != "loaded":
            timer_bad = "找不到它的排程（timer），不會再自動執行"
        elif timer.get("ActiveState") != "active":
            timer_bad = f"它的排程（timer）沒有啟用（{timer.get('ActiveState') or '未知'}），不會再自動執行"
    if svc.get("LoadState") not in (None, "loaded"):
        item["status"], notes = "warn", ["系統上找不到這個排程"]
    elif svc.get("ActiveState") == "activating":
        notes.append("正在執行")
    elif last_run is None:
        if boot is not None and show and now - boot > limit:
            item["status"] = "bad"
            notes.append(f"開機已 {(now - boot) / HOUR:.0f} 小時，仍然沒有任何執行紀錄（預期{f['schedule']}）")
        else:
            item["status"] = "warn"
            notes.append("還沒有執行紀錄（剛開機，還沒到執行時間）")
    elif now - last_run > limit:
        item["status"] = "bad"
        hours = (now - last_run) / HOUR
        notes.append(f"已經 {hours:.0f} 小時沒有執行（預期{f['schedule']}）" if hours >= 1
                     else f"已經 {int((now - last_run) // 60)} 分鐘沒有執行（預期{f['schedule']}）")
    if item["status"] != "bad":
        if result and result != "success":
            item["status"] = "warn"
            notes.append("上次執行失敗（「服務異常」通知會另外處理）")
        if item["outcome"] == "需要登入":
            item["status"] = "warn"
            notes.append("需要重新登入 faucet")
        elif item["outcome"] == "部分成功":
            item["status"] = "warn"
    # 服務本身也不存在（整個 faucet 被移除）時維持上面的「找不到」注意，不當成異常
    if timer_bad and svc.get("LoadState") == "loaded" and svc.get("ActiveState") != "activating":
        item["status"] = "bad"
        notes.insert(0, timer_bad)
    item["note"] = "；".join(notes)
    return item


# ---------- 餘額 ----------
def rpc_call(url, method, params, timeout=RPC_TIMEOUT):
    data = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json",
                                                          "User-Agent": "chijiun-faucet-report/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read(65536)
    d = json.loads(body.decode("utf-8"))
    r = d.get("result") if isinstance(d, dict) else None
    if not isinstance(r, str) or not HEX.match(r):
        raise ValueError("回應格式不對")
    return int(r, 16)


def query_balance(chain, address):
    """依序試每個 RPC：chainId 必須相符。回傳 (wei 或 None, 錯誤)。錯誤訊息不含網址以外的細節。"""
    err = "查不到"
    for url in chain["rpc"]:
        try:
            if rpc_call(url, "eth_chainId", []) != chain["chain_id"]:
                err = "RPC 回報的鏈不對"
                continue
            return rpc_call(url, "eth_getBalance", [address, "latest"]), None
        except Exception as e:  # noqa: BLE001  任何網路或格式錯誤都換下一個
            err = f"查不到（{type(e).__name__}）"
    return None, err


def valid_rows(value):
    """快照檔裡一條鏈的紀錄：只留 [整數時間戳, None 或十進位數字字串]，其他（型別不對、壞掉的）丟掉，依時間排序。"""
    rows = []
    for r in value if isinstance(value, list) else []:
        if not (isinstance(r, list) and len(r) == 2 and isinstance(r[0], int) and not isinstance(r[0], bool)):
            continue
        v = r[1]
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            v = str(v)
        if v is None or (isinstance(v, str) and v.isascii() and v.isdigit() and len(v) <= 78):
            rows.append([r[0], v])
    return sorted(rows, key=lambda r: r[0])


def addr_tag(address):
    """快照記下收款地址的雜湊（不存地址本身），地址換掉時才知道舊快照不能拿來比較。"""
    return hashlib.sha256(address.lower().encode()).hexdigest()[:16] if address else None


def query_all(chains, address, budget, query=query_balance):
    """平行查詢多條鏈，合計最多 budget 秒（DNS 卡住也一樣，因為是等執行緒而不是等 socket）。

    沒在時間內查完的記為 None。回傳 {chain key: wei 或 None}。
    """
    results = dict.fromkeys(c["key"] for c in chains)

    def work(c):
        try:
            results[c["key"]] = query(c, address)[0]
        except Exception:  # noqa: BLE001
            results[c["key"]] = None

    threads = [threading.Thread(target=work, args=(c,), daemon=True) for c in chains]
    deadline = time.monotonic() + budget
    for t in threads:
        t.start()
    for t in threads:
        t.join(max(0.0, deadline - time.monotonic()))
    return {k: (results[k] if not t.is_alive() else None) for k, t in zip(results, threads)}


def take_snapshots(snap, address, now, query=query_balance, budget=RPC_BUDGET):
    """距離上次查詢超過 SNAPSHOT_EVERY 才查一次。失敗（含逾時）也記一筆（值是 None），之後計算時跳過，
    也不會因為失敗就每 5 分鐘重查。收款地址換掉時清掉舊快照，避免跨地址相減。"""
    tag = addr_tag(address)
    if tag and snap.get("_addr") not in (None, tag):
        snap = {}
    if tag:
        snap["_addr"] = tag
    rows_by = {c["key"]: [r for r in valid_rows(snap.get(c["key"])) if now - r[0] <= SNAPSHOT_KEEP] for c in CHAINS}
    due = [c for c in CHAINS if not rows_by[c["key"]] or now - rows_by[c["key"]][-1][0] >= SNAPSHOT_EVERY]
    got = query_all(due, address, budget, query) if (due and address) else dict.fromkeys(c["key"] for c in due)
    for c in CHAINS:
        if c in due:
            wei = got.get(c["key"])
            rows_by[c["key"]].append([now, str(wei) if isinstance(wei, int) and wei >= 0 else None])
        snap[c["key"]] = rows_by[c["key"]]
    return snap


def fmt_amount(wei, decimals=18, places=4):
    """wei（整數）→ 字串，最多 places 位小數，去掉多餘的 0。正數不加號。"""
    q = Decimal(wei) / (Decimal(10) ** decimals)
    s = f"{q:.{places}f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def nearest(rows, target, tolerance):
    best = None
    for t, v in rows:
        if v is None or abs(t - target) > tolerance:
            continue
        if best is None or abs(t - target) < abs(best[0] - target):
            best = (t, v)
    return best


def balance_summary(snap, now):
    out = []
    for c in CHAINS:
        rows = valid_rows(snap.get(c["key"]))
        latest = rows[-1] if rows else None
        item = {"chain": c["key"], "label": c["label"], "symbol": c["symbol"], "balance": None, "checked": None,
                "change_24h": None, "change_7d": None, "error": None}
        # 只用「最近一次查詢」的結果；最近一次失敗就顯示查不到，不拿更早的值冒充
        if not latest or latest[1] is None or now - latest[0] > 2 * HOUR:
            item["error"] = "查不到"
            item["checked"] = latest[0] if latest else None
            out.append(item)
            continue
        cur = int(latest[1])
        item.update(balance=fmt_amount(cur), checked=latest[0])
        for key, span, tol in (("change_24h", DAY, 2 * HOUR), ("change_7d", 7 * DAY, 6 * HOUR)):
            old = nearest(rows[:-1], latest[0] - span, tol)
            if old is not None:
                diff = cur - int(old[1])
                item[key] = ("+" if diff > 0 else "") + fmt_amount(diff)
        out.append(item)
    return out


# ---------- 主程式 ----------
def celo_last_success(path=None):
    path = path or os.path.join(CELO_STATE_DIR, "last-success")
    try:
        return int(os.stat(path).st_mtime)
    except OSError:
        return None


def build(now, show, show_err, journals, address, snap, boot=None, journal_source=None):
    """純函式：組出 faucet.json 的內容。journals 是 {key: entries 或 None}。"""
    journal_ok = all(v is not None for v in journals.values()) if journals else False
    faucets = []
    if show is None:
        show = {}
    for f in FAUCETS:
        entries = journals.get(f["key"])
        runs = summarize_runs(f["key"], entries) if entries else []
        faucets.append(judge(f, show, now, runs, journal_ok, celo_last_success() if f["key"] == "celo" else None, boot))
    return {
        "version": 1, "updated": int(now), "address": short(address),
        "journal": journal_ok, "journal_source": journal_source if journal_ok else None,
        "journal_note": None if journal_ok else "領取筆數需要讀取系統日誌的權限，目前沒有開放，只顯示執行時間與結果",
        "error": show_err,
        "faucets": faucets,
        "balances": balance_summary(snap, now),
    }


def collect_journals(now, export_path, budget_end):
    """回傳 ({key: entries 或 None}, 來源說明)。匯出檔存在且夠新就用它，否則直接 journalctl（每次都扣整體預算）。"""
    keys = [f for f in FAUCETS if f["kind"] in ("claim", "sweep")]
    text = read_journal_export(export_path, now)
    if text is not None:
        return {f["key"]: parse_journal_json(text, f["unit"]) for f in keys}, "export"
    journals = {}
    for f in keys:
        left = budget_end - time.monotonic()
        if left < 2:
            journals[f["key"]] = None
            continue
        entries, err = read_journal(f["unit"], timeout=min(15, left))
        journals[f["key"]] = entries
        if err:
            print(f"journal：{err}", file=sys.stderr)
            break     # 沒權限的話其他單元也一樣，不浪費時間
    for f in keys:
        journals.setdefault(f["key"], None)
    return journals, "journalctl"


def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def write_json(path, data, mode=0o644):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def main(run_budget=RUN_BUDGET, rpc_budget=RPC_BUDGET):
    """整次執行控制在 run_budget 秒內：systemctl 與 journal 用前段，查餘額最多 rpc_budget 秒。
    查餘額之前先寫一次 faucet.json（餘額用既有快照，太舊就是「查不到」），就算後面被砍也有最新的排程狀態。"""
    start, now = time.monotonic(), int(time.time())
    end = start + run_budget
    state_path = os.path.join(os.environ.get("STATE_DIRECTORY", "."), "faucet-balances.json")
    runtime = os.environ.get("RUNTIME_DIRECTORY", ".")
    out_path = os.path.join(runtime, "faucet.json")
    show, show_err = collect_units(timeout=min(10, max(1, run_budget / 4)))
    journals, source = collect_journals(now, os.path.join(runtime, JOURNAL_EXPORT_NAME), end - rpc_budget - 3)
    address, boot = read_beneficiary(), boot_time(now)
    snap = load_json(state_path)
    out = build(now, show, show_err, journals, address, snap, boot, source)
    write_json(out_path, out)
    left = end - time.monotonic() - 2
    if left > 1:
        snap = take_snapshots(snap, address, now, budget=min(rpc_budget, left))
        write_json(state_path, snap)
        out = build(now, show, show_err, journals, address, snap, boot, source)
        write_json(out_path, out)
    print("；".join(f"{x['title']}：{x['outcome']}" + (f" {x['claimed']} 筆" if x["claimed"] is not None else "")
                   for x in out["faucets"] if x["kind"] != "check")
          + "；" + "；".join(f"{b['label']} {b['balance'] or b['error']}" for b in out["balances"]))


if __name__ == "__main__":
    main()
