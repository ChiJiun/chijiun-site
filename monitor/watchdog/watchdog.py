#!/usr/bin/env python3
"""站外看門狗：放在另一台 VM 上，定時檢查網站，連續失敗才用 Telegram 通知。

設計重點：
- 只用標準函式庫；每分鐘由 systemd timer 執行一次，狀態存在 $STATE_DIRECTORY/state.json。
- 連續失敗 FAIL_THRESHOLD 次（預設 3，約 3 分鐘）才發出警報，恢復時發一則通知，避免瞬間抖動。
- 每天固定時段（HEARTBEAT_HOUR，台北時間）發一則「看門狗還活著」，看門狗自己掛了也能從沒收到而察覺。
- 沒設定 TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID 時只寫日誌（journalctl），不會報錯。

服務自動盤點（A1 的 monitor/bin/service-inventory.py 每分鐘產生服務清單）：
- 每分鐘經 Oracle 私有網路，用專用的唯讀 SSH 金鑰向 A1 拉取服務清單。A1 那邊把這把金鑰限定成
  「只能 cat 服務清單」，所以這把金鑰外流也只能讀到清單。
- 清單裡的服務異常（連續 FAIL_THRESHOLD 次）、出現新服務、A1 沒有回報清單，都會通知。
- 清單裡的 Caddy 網域（只做轉址的除外）會自動加做外部檢查，新網域不用改這支程式。
- 清單的內容一律當成不可信的資料：字串會截短並去掉控制字元，網址只接受 https 且必須解析到公網位址。
"""
import ipaddress
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# (名稱, 網址, 可接受的狀態碼, 內容必須包含的字串或 None)
CHECKS = [
    ("個人網站 chijiun.com", "https://chijiun.com/", {200}, "翁祺鈞"),
    ("stats-ai", "https://stats.chijiun.com/healthz", {200}, None),
    ("ncu-backend 健康", "https://ncu-backend.chijiun.com/health", {200}, None),
    ("ncu-backend 就緒", "https://ncu-backend.chijiun.com/ready", {200}, None),
    # 未登入的 Kuma 首頁回 200 或轉址到登入頁；只要 Caddy/Kuma 活著就算正常
    ("監控站 monitor", "https://monitor.chijiun.com/", {200, 301, 302}, None),
]

TIMEOUT = int(os.environ.get("CHECK_TIMEOUT", "15"))
# 時間預算（systemd 單元的 TimeoutStartSec=55 是最後保底，程式自己要在那之前結束並存好檔）：
#   拉清單最多 SVC_FETCH_TIMEOUT(15) 秒 → 外部檢查合計最多 CHECKS_DEADLINE(20) 秒 → 剩下的給 Telegram 與存檔。
#   整次執行預算 RUN_BUDGET(48) 秒；Telegram 每則最多 TG_SEND_MAX(8) 秒，剩不到 TG_MIN_LEFT 秒就不送，
#   一則送失敗後同一次執行不再送（下一分鐘重試），最後保留 SAVE_RESERVE 秒寫 state.json 與 status.json。
CHECKS_DEADLINE = int(os.environ.get("CHECKS_DEADLINE", str(TIMEOUT + 5)))
RUN_BUDGET = 48
TG_SEND_MAX = 8
TG_MIN_LEFT = 4
SAVE_RESERVE = 2
TG_API = "https://api.telegram.org"
RUN = {"started": None, "tg_down": False}
OUTBOX_KEEP = 6 * 3600          # 送不出去的恢復／移除訊息最多保留這麼久
OUTBOX_MAX = 30
CHECK_WORKERS = 12
BODY_LIMIT = 200_000
FAIL_THRESHOLD = int(os.environ.get("FAIL_THRESHOLD", "3"))
HEARTBEAT_HOUR = int(os.environ.get("HEARTBEAT_HOUR", "9"))  # 台北時間；設 -1 關閉
TZ = timezone(timedelta(hours=8))
UA = "chijiun-watchdog/1.0"
STATE_DIR = os.environ.get("STATE_DIRECTORY", ".")
STATE_FILE = os.path.join(STATE_DIR, "state.json")

# 服務清單的拉取設定。私鑰由 systemd 的 LoadCredential 交給這支程式（只有這個服務讀得到）。
SVC_HOST = os.environ.get("SVC_HOST", "10.0.0.37")          # A1 的私有 IP
SVC_USER = os.environ.get("SVC_USER", "wdsvc")
SVC_KEY = os.environ.get("SVC_KEY") or os.path.join(os.environ.get("CREDENTIALS_DIRECTORY", "/nonexistent"), "svc_key")
SVC_KNOWN_HOSTS = os.environ.get("SVC_KNOWN_HOSTS", "/etc/chijiun-watchdog/svc_known_hosts")
SVC_STALE = int(os.environ.get("SVC_STALE", "300"))        # 清單超過這麼久沒更新就算過期
SVC_MAX_BYTES = 1_000_000
SVC_FETCH_TIMEOUT = 15
MAX_DOMAINS, MAX_EXTRA = 40, 20
NOTIFIED_KEEP = 30 * 86400
NOTIFIED_MAX = 500              # 「已通知過的新服務」最多記這麼多筆，超過刪最舊的
NEW_NOTIFY_PER_HOUR = 4         # 「發現新服務」每小時最多發幾則，超過的下個小時再發
HOSTNAME = re.compile(r"^(?=.{1,253}$)(?!-)[a-z0-9-]{1,63}(?<!-)(\.(?!-)[a-z0-9-]{1,63}(?<!-))+$")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # 不跟隨轉址，直接看原始狀態碼
        return None


def read_body(resp, needle, deadline):
    """在整體期限內讀回應內容，讀到 needle 就停。

    resp.read 的 timeout 只限制「單次」socket 讀取；對方每秒送一點點（例如 SSE 串流）會讓它永遠讀不完，
    所以這裡自己分段讀，並以 time.monotonic() 的整體期限中止。回傳 (body, 是否逾時)。
    """
    body, want = b"", needle.encode()
    while len(body) < BODY_LIMIT:
        left = deadline - time.monotonic()
        if left <= 0:
            return body, True
        try:   # 單次讀取最多等到整體期限為止（拿不到底層 socket 就維持原本的 timeout）
            resp.fp.raw._sock.settimeout(max(0.1, left))
        except AttributeError:
            pass
        try:
            chunk = resp.read1(8192) if hasattr(resp, "read1") else resp.read(8192)
        except socket.timeout:
            return body, True
        if not chunk:
            break
        body += chunk
        if want in body:
            break
    return body, False


def check(url, ok_codes, needle):
    """ok_codes 是 None 時用「活著就好」的標準：HTTP 狀態 < 500（401/403/404/轉址都算活著）。

    只有要比對內容（needle）的檢查才讀 body，而且有整體期限；其他檢查拿到狀態碼就關閉連線。
    """
    opener = urllib.request.build_opener(NoRedirect, urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    started = time.monotonic()
    timed_out = False
    try:
        try:
            resp = opener.open(req, timeout=TIMEOUT)
            try:
                code, body = resp.status, b""
                if needle and (ok_codes is None or code in ok_codes):
                    body, timed_out = read_body(resp, needle, started + TIMEOUT)
            finally:
                resp.close()
        except urllib.error.HTTPError as e:
            code, body = e.code, b""
            e.close()
    except Exception as e:  # noqa: BLE001  連線、逾時、憑證錯誤都算失敗
        return False, f"連線失敗：{type(e).__name__}: {str(e)[:80]}", None
    if timed_out:
        return False, f"HTTP {code} 但 {TIMEOUT} 秒內沒讀完內容（逾時）", int((time.monotonic() - started) * 1000)
    ms = int((time.monotonic() - started) * 1000)
    if ok_codes is None:
        if code >= 500:
            why = "Cloudflare 連不到主機" if code == 530 or 520 <= code <= 527 else "伺服器錯誤"
            return False, f"HTTP {code}（{why}）", ms
        return True, f"HTTP {code}", ms
    if code not in ok_codes:
        return False, f"HTTP {code}（預期 {'/'.join(map(str, sorted(ok_codes)))}）", ms
    if needle and needle.encode() not in body:
        return False, f"HTTP {code} 但內容不含「{needle}」", ms
    return True, f"HTTP {code}", ms


def public_https(url):
    """清單給的網址只接受 https、主機是網域（不是 IP）、而且解析出來全是公網位址。

    清單來自 A1；萬一 A1 被入侵，也不能叫這台去連私有網段或雲端的 metadata 位址。
    回傳 None 代表可以檢查，否則回傳拒絕的原因。
    """
    try:
        u = urllib.parse.urlsplit(url)
        host = (u.hostname or "").lower()
        if u.scheme != "https" or u.username or u.password or u.port not in (None, 443) or not HOSTNAME.match(host):
            return "網址格式不接受"
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return "DNS 查不到這個網域"
    except (ValueError, OSError):
        return "網址格式不接受"
    for info in infos:
        if not ipaddress.ip_address(info[4][0]).is_global:
            return "解析到非公網位址，不檢查"
    return None


def check_alive(url):
    why = public_https(url)
    if why:
        return False, why, None
    return check(url, None, None)


def time_left():
    """這次執行還剩多少秒（RUN_BUDGET 減掉已經用掉的）。main() 還沒開始計時時當作無限。"""
    if RUN["started"] is None:
        return float("inf")
    return RUN_BUDGET - (time.monotonic() - RUN["started"])


def _post_telegram(url, data, timeout):
    urllib.request.urlopen(url, data=data, timeout=timeout).read(65536)


def send_telegram(text):
    """送出一則 Telegram，回傳是否確定送成功。

    單則有硬性總時限：在 daemon 執行緒裡送，最多等 TG_SEND_MAX 秒（DNS 卡住也一樣）；
    這次執行剩不到 TG_MIN_LEFT 秒就不送；同一次執行裡有一則送失敗，後面的都先不送（多半是網路有問題），
    全部留到下一分鐘重試（呼叫端只在送成功時才標記已通知）。
    """
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        print("[未設定 Telegram，只寫日誌]", text.replace("\n", " | "))
        return False
    first = " | ".join(text.splitlines()[:2])[:160]
    if RUN["tg_down"]:
        print("略過 Telegram（這次執行先前送出失敗，下一分鐘再試）：" + first)
        return False
    left = time_left()
    if left < TG_MIN_LEFT:
        print(f"略過 Telegram（這次執行只剩 {max(0, int(left))} 秒，下一分鐘再試）：" + first)
        return False
    cap = min(TG_SEND_MAX, left - SAVE_RESERVE)
    data = urllib.parse.urlencode({"chat_id": chat, "text": text[:3900], "disable_web_page_preview": "true"}).encode()
    result = {}

    def worker():
        try:
            _post_telegram(f"{TG_API}/bot{token}/sendMessage", data, cap)
            result["ok"] = True
        except Exception as e:  # noqa: BLE001  錯誤訊息可能含 token，只記型別
            result["err"] = type(e).__name__

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    t.join(cap)
    if result.get("ok"):
        print("已送出 Telegram：" + first)   # 日誌留一筆，方便事後核對發過什麼
        return True
    RUN["tg_down"] = True
    print(f"Telegram 發送失敗：{result.get('err') or f'{cap:.0f} 秒內沒有完成'}", file=sys.stderr)
    return False


def persist(state):
    """送出成功後立刻存檔，避免存檔前被砍掉、下一分鐘重送同一則。"""
    try:
        save_state(state)
    except OSError as e:
        print(f"存檔失敗：{type(e).__name__}", file=sys.stderr)


def notify(state, text, on_sent=None):
    """送出通知；成功才執行 on_sent（標記已通知）並立刻存檔。回傳是否送成功。"""
    if not send_telegram(text):
        return False
    if on_sent:
        on_sent()
    persist(state)
    return True


def queue_info(state, lines, now_ts):
    """恢復、移除這類「告知」訊息先放進 outbox，最後合併成一則送出；送不出去就留到下一分鐘。"""
    box = [x for x in as_list(state.get("outbox")) if isinstance(x, dict) and isinstance(x.get("t"), int)
           and now_ts - x["t"] < OUTBOX_KEEP]
    box += [{"t": now_ts, "line": line} for line in lines]
    state["outbox"] = box[-OUTBOX_MAX:]


def flush_info(state):
    box = [x for x in as_list(state.get("outbox")) if isinstance(x, dict)]
    if box and not (os.environ.get("TELEGRAM_BOT_TOKEN", "").strip() and os.environ.get("TELEGRAM_CHAT_ID", "").strip()):
        print("[未設定 Telegram，只寫日誌]", " | ".join(clean(x.get("line"), 300) for x in box))
        state["outbox"] = []          # 沒設定 Telegram 時只寫一次日誌，不每分鐘重複
    elif box:
        notify(state, "【看門狗】\n" + "\n".join(clean(x.get("line"), 300) for x in box),
               on_sent=lambda: state.update(outbox=[]))


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


def host_stats():
    """小主機自己的用量，讀 /proc，失敗就回傳空的。"""
    out = {}
    try:
        with open("/proc/loadavg") as f:
            out["load1"] = float(f.read().split()[0])
        mem = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, v = line.split(":")
                mem[k] = int(v.split()[0])
        out["mem_total_mb"] = round(mem["MemTotal"] / 1024)
        out["mem_used_pct"] = round(100 * (1 - mem["MemAvailable"] / mem["MemTotal"]), 1)
        with open("/proc/uptime") as f:
            out["uptime_s"] = int(float(f.read().split()[0]))
    except (OSError, ValueError, KeyError):
        pass
    return out


# ---------- 服務清單（來自 A1） ----------
def clean(value, limit=80):
    """清單裡的字串一律當成不可信：轉字串、去掉控制字元與換行、截短。"""
    text = "".join(ch for ch in str(value if value is not None else "") if ch.isprintable())
    return text[:limit]


def fetch_services_raw():
    """用唯讀金鑰向 A1 拉取服務清單的原始內容。回傳 (bytes 或 None, 錯誤訊息)。"""
    if not os.path.isfile(SVC_KEY) or not os.path.isfile(SVC_KNOWN_HOSTS):
        return None, "尚未設定拉取金鑰"
    cmd = ["/usr/bin/ssh", "-T", "-F", "/dev/null", "-i", SVC_KEY,
           "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
           "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={SVC_KNOWN_HOSTS}",
           "-o", "GlobalKnownHostsFile=/dev/null", f"{SVC_USER}@{SVC_HOST}"]
    # stdout 最多只讀 SVC_MAX_BYTES+1 位元組，超過就砍掉 ssh，不讓對方灌爆記憶體；
    # stderr 寫到暫存檔（不會因為管線塞滿而卡住），只讀前 2000 位元組進日誌。
    killed = threading.Event()

    def kill():
        killed.set()
        p.kill()

    try:
        with tempfile.TemporaryFile() as errf:
            p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errf)
            fetch_started = time.monotonic()
            timer = threading.Timer(SVC_FETCH_TIMEOUT, kill)
            timer.start()
            try:
                out = p.stdout.read(SVC_MAX_BYTES + 1)
                if len(out) > SVC_MAX_BYTES:
                    p.kill()
                    p.wait(timeout=5)
                    return None, "內容太大"
                code = p.wait(timeout=max(1, SVC_FETCH_TIMEOUT - (time.monotonic() - fetch_started)))
            finally:
                timer.cancel()
                p.stdout.close()
                if p.poll() is None:
                    p.kill()
            errf.seek(0)
            err = errf.read(2000)
    except subprocess.TimeoutExpired:
        return None, "連線逾時"
    except OSError as e:
        return None, f"無法執行 ssh：{type(e).__name__}"
    if killed.is_set():
        return None, "連線逾時"
    if code != 0:
        # ssh 的錯誤訊息只寫進日誌，不放進通知
        print("拉取服務清單失敗：" + clean(err.decode("utf-8", "replace"), 200), file=sys.stderr)
        return None, "SSH 連線失敗"
    return out, None


def as_list(value):
    """清單裡「應該是陣列」的欄位：不是陣列就當成空的（例如 "containers": 5）。"""
    return value if isinstance(value, list) else []


def parse_services(raw, now):
    """驗證並整理清單。回傳 (清單 dict 或 None, 錯誤訊息)。清單過期時兩個都有值。

    清單是不可信的資料：任何格式錯誤（型別不對、巢狀太深……）都回傳「內容不是預期的格式」，不丟例外。
    """
    if raw is None or len(raw) > SVC_MAX_BYTES:
        return None, "內容太大或是空的"
    try:
        return _parse_services(raw, now)
    except Exception as e:  # noqa: BLE001  任何意外都當成格式不對，不能讓看門狗停擺
        print(f"服務清單格式錯誤：{type(e).__name__}", file=sys.stderr)
        return None, "內容不是預期的格式"


FAUCET_TS_MIN = 1_577_836_800      # 2020-01-01


def parse_faucets(f):
    """services.json 的 faucets 欄位（舊版沒有這欄 → None）。只取每日回報要用的欄位，字串都清理過。"""
    if not isinstance(f, dict) or not isinstance(f.get("updated"), int):
        return None
    out = {"stale": f.get("stale") is True, "journal": f.get("journal") is True, "faucets": [], "balances": []}
    newest = time.time() + 86400
    for x in as_list(f.get("faucets"))[:10]:
        if isinstance(x, dict) and x.get("kind") in ("claim", "sweep"):
            num = lambda k: x.get(k) if isinstance(x.get(k), int) and not isinstance(x.get(k), bool) else None  # noqa: E731
            last = num("last_run")
            if last is not None and not FAUCET_TS_MIN <= last <= newest:
                last = None     # 時間戳超出合理範圍（否則 fromtimestamp 會丟例外，整則每日回報送不出去）
            out["faucets"].append({"title": clean(x.get("title"), 40), "outcome": clean(x.get("outcome"), 12),
                                   "last_run": last, "claimed": num("claimed"),
                                   "expected": num("expected"), "status": clean(x.get("status"), 4)})
    for b in as_list(f.get("balances"))[:4]:
        if isinstance(b, dict):
            out["balances"].append({k: clean(b.get(k), 30) if b.get(k) is not None else None
                                    for k in ("label", "symbol", "balance", "change_24h")})
    return out


def faucet_lines(fc):
    """每日回報的 faucet 摘要（精簡兩行）。fc 是 parse_faucets 的結果。"""
    if not fc:
        return []
    parts = []
    for x in fc["faucets"]:
        when = datetime.fromtimestamp(x["last_run"], TZ).strftime("%m/%d %H:%M") if x["last_run"] else "沒有紀錄"
        count = ""
        if x["claimed"] is not None:
            count = f" {x['claimed']}/{x['expected']}" if x["expected"] else f" {x['claimed']} 筆"
        parts.append(f"{x['title']} {when} {x['outcome']}{count}")
    lines = ["Faucet：" + ("；".join(parts) or "沒有資料") + ("（報告過期）" if fc["stale"] else "")]
    bal = [f"{b['label']} {b['balance']} {b['symbol']}（24h {b['change_24h'] or '資料不足'}）" if b["balance"]
           else f"{b['label']} 查不到" for b in fc["balances"]]
    if bal:
        lines.append("收款地址餘額：" + "；".join(bal) + "（餘額變化含歸集與其他轉帳，不等於領到的數量）")
    return lines


def _parse_services(raw, now):
    d = json.loads(raw.decode("utf-8"))   # 巢狀太深會丟 RecursionError，由 parse_services 接住
    if not isinstance(d, dict) or not isinstance(d.get("updated"), int) or isinstance(d.get("updated"), bool):
        raise ValueError("格式不對")

    def rows(key):
        return [r for r in as_list(d.get(key)) if isinstance(r, dict) and isinstance(r.get("name"), str) and r["name"]]

    items = []
    for kind, label, key in (("container", "容器", "containers"), ("systemd", "系統服務", "systemd")):
        for r in rows(key)[:200]:
            name = clean(r["name"])
            title = clean(r.get("title") or name)
            items.append({
                "key": f"{kind}:{name}", "kind": kind, "label": label, "name": name,
                "show": title if title == name else f"{title}（{name}）",
                "status": r.get("status") if r.get("status") in ("ok", "warn", "bad") else "ok",
                "note": clean(r.get("note"), 120), "new": r.get("new") is True, "image": clean(r.get("image"), 60),
            })
    for r in [p for p in as_list(d.get("problems")) if isinstance(p, dict)][:10]:
        name = clean(r.get("name") or "盤點程式")
        items.append({"key": f"problem:{name}", "kind": "problem", "label": "盤點", "name": name, "show": name,
                      "status": r.get("status") if r.get("status") in ("warn", "bad") else "warn",
                      "note": clean(r.get("note"), 120), "new": False, "image": ""})
    domains = []
    for r in rows("domains")[:MAX_DOMAINS * 2]:
        name = clean(r["name"], 253).lower()
        if not HOSTNAME.match(name):
            continue
        domains.append({"key": f"domain:{name}", "kind": "domain", "label": "網域", "name": name, "show": name,
                        "skip": r.get("redirect_only") is True or r.get("ignored") is True, "new": r.get("new") is True})
    extra = []
    for r in [x for x in as_list(d.get("extra_checks")) if isinstance(x, dict)][:MAX_EXTRA]:
        url = clean(r.get("url"), 200)
        if url.startswith("https://"):
            extra.append({"name": clean(r.get("name") or url, 60), "url": url})
    dg = d.get("digest") if isinstance(d.get("digest"), dict) else {}

    def names(key):
        return [f"{clean(x.get('kind_label'), 10)} {clean(x.get('name'))}".strip()
                for x in as_list(dg.get(key)) if isinstance(x, dict)][:20]

    inv = {"updated": d["updated"], "items": items, "domains": domains, "extra": extra,
           "added": names("added"), "removed": names("removed"), "faucets": parse_faucets(d.get("faucets"))}
    age = now - d["updated"]
    if age > SVC_STALE:
        return inv, f"清單已 {int(age // 60)} 分鐘沒有更新"
    return inv, None


def domain_checks(domains, extra, static_urls):
    """由清單產生外部檢查：每個網域（跳過只做轉址／設定忽略的）GET https://<網域>/，加上額外指定的網址。"""
    out, seen = [], set(static_urls)
    for d in domains:
        if d.get("skip"):
            continue
        url = f"https://{d['name']}/"
        if url in seen:      # 已經有寫死的檢查（更嚴格），不重複
            continue
        seen.add(url)
        out.append({"name": f"網域 {d['name']}", "url": url, "kind": "domain", "domain": d["name"]})
        if len(out) >= MAX_DOMAINS:
            break
    for e in extra[:MAX_EXTRA]:
        if e["url"] not in seen:
            seen.add(e["url"])
            out.append({"name": f"額外 {e['name']}", "url": e["url"], "kind": "extra", "domain": None})
    return out


def track(st, failing, now_hm):
    """共用的「連續失敗才警報」計數。回傳 "alert"（這次該發警報）/ "recovered"（剛恢復）/ None。"""
    if not failing:
        was = st.get("alerted")
        st.update(fails=0, alerted=False, since=None)
        return "recovered" if was else None
    st["fails"] = st.get("fails", 0) + 1
    st["since"] = st.get("since") or now_hm
    if st["fails"] >= FAIL_THRESHOLD and not st.get("alerted"):
        return "alert"
    return None


def write_status(results, checks, svc_status):
    """給總覽頁讀的摘要。不含 token 或任何機密；只有檢查結果、服務清單的拉取狀況與主機用量。"""
    status = {
        "updated": int(time.time()),
        "host": os.uname().nodename,
        "threshold": FAIL_THRESHOLD,
        "telegram": bool(os.environ.get("TELEGRAM_BOT_TOKEN", "").strip() and os.environ.get("TELEGRAM_CHAT_ID", "").strip()),
        "checks": [dict(r, fails=checks[r["name"]]["fails"], alerted=checks[r["name"]]["alerted"]) for r in results],
        "services": svc_status,
        "host_stats": host_stats(),
    }
    tmp = os.path.join(STATE_DIR, "status.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(status, f, ensure_ascii=False)
    os.replace(tmp, os.path.join(STATE_DIR, "status.json"))


def run_checks(plan, deadline=None):
    """平行跑外部檢查，全部合計不超過 CHECKS_DEADLINE 秒；期限到了還沒結束的記為逾時。

    用 daemon 執行緒而不是 ThreadPoolExecutor：卡住的檢查不會讓程式結束時還在等它
    （ThreadPoolExecutor 在程式結束時會等所有工作做完）。寫死的檢查排在最前面，最先開始跑。
    """
    if deadline is None:   # 也不能吃掉後面送 Telegram 與存檔的時間
        deadline = time.monotonic() + max(1, min(CHECKS_DEADLINE, time_left() - TG_SEND_MAX - SAVE_RESERVE - 3))
    outcomes = [None] * len(plan)
    lock, queue = threading.Lock(), list(range(len(plan)))

    def worker():
        while True:
            with lock:
                if not queue or time.monotonic() >= deadline:
                    return
                i = queue.pop(0)
            p = plan[i]
            try:
                r = check(p["url"], p["codes"], p["needle"]) if p["kind"] == "static" else check_alive(p["url"])
            except Exception as e:  # noqa: BLE001
                r = (False, f"檢查程式錯誤：{type(e).__name__}", None)
            outcomes[i] = r

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(min(CHECK_WORKERS, len(plan)))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(max(0, deadline - time.monotonic()))
    with lock:
        queue.clear()       # 期限到了：還沒開始的不再開始
    return [r if r is not None else (False, f"逾時（外部檢查合計超過 {CHECKS_DEADLINE} 秒仍未完成）", None)
            for r in outcomes]


def fetch_and_parse(now_ts):
    """拉取並解析服務清單。任何意外都當成「拉不到清單」，絕不讓例外中斷後面的外部檢查。"""
    try:
        raw, pull_err = fetch_services_raw()
        configured = pull_err != "尚未設定拉取金鑰"
        inv = None
        if raw is not None:
            inv, pull_err = parse_services(raw, now_ts)
        return configured, inv, pull_err
    except Exception as e:  # noqa: BLE001
        print("拉取服務清單時發生錯誤：\n" + traceback.format_exc(limit=3), file=sys.stderr)
        return True, None, f"拉取或解析清單時發生錯誤（{type(e).__name__}）"


def build_plan(cache):
    """寫死的檢查一定在；清單（或上次的快取）產生的網域檢查出問題時就只跑寫死的。"""
    plan = [{"name": n, "url": u, "kind": "static", "domain": None, "codes": c, "needle": k} for n, u, c, k in CHECKS]
    try:
        domains = [d for d in as_list(cache.get("domains")) if isinstance(d, dict) and isinstance(d.get("name"), str)]
        extra = [e for e in as_list(cache.get("extra")) if isinstance(e, dict) and isinstance(e.get("url"), str)]
        for p in plan:   # 寫死的檢查如果剛好就是某網域的首頁，標上網域，總覽頁可以對應
            parts = urllib.parse.urlsplit(p["url"])
            if parts.path == "/" and any(d["name"] == parts.hostname for d in domains):
                p["domain"] = parts.hostname
        plan += [dict(x, codes=None, needle=None) for x in domain_checks(domains, extra, {p["url"] for p in plan})]
    except Exception:  # noqa: BLE001
        print("產生網域檢查時發生錯誤，只做寫死的檢查：\n" + traceback.format_exc(limit=3), file=sys.stderr)
        del plan[len(CHECKS):]
    return plan


def process_services(state, inv, hm, now_ts):
    """服務清單的內容：服務異常（連續 3 次）、恢復、新服務。"""
    svc = state.setdefault("svc", {})
    notified = state.setdefault("svc_new", {})
    down, up, mark, fresh_new = [], [], [], []
    for it in inv["items"]:
        st = svc.setdefault(it["key"], {"fails": 0, "alerted": False, "since": None})
        st["show"] = it["show"]
        since, fails = st.get("since") or hm, st.get("fails", 0) + 1
        event = track(st, it["status"] == "bad", hm)
        if event == "alert":
            down.append(f"🔴 {it['label']} {it['show']} 異常（自 {since} 起連續 {fails} 次）：{it['note']}")
            mark.append(st)
        elif event == "recovered":
            up.append(f"✅ {it['label']} {it['show']} 已恢復（{it['note']}）")
    present = {it["key"] for it in inv["items"]}
    for key in [k for k in svc if k not in present]:
        if svc[key].get("alerted"):
            up.append(f"ℹ️ {svc[key].get('show') or key} 已從 A1 移除，不再追蹤")
        del svc[key]
    if down:
        notify(state, "【看門狗】VM 上的服務異常\n" + "\n".join(down) + "\n（來自 A1 的服務盤點）",
               on_sent=lambda: [st.update(alerted=True) for st in mark])
    queue_info(state, up, now_ts)

    # 新服務：每個只通知一次，送出成功才記下來。A1 的盤點程式要連續 3 次都看到才會標 new，
    # 所以這裡看到 new 就可以直接通知；另外限制每小時最多 NEW_NOTIFY_PER_HOUR 則，避免異常情況洗版。
    for it in inv["items"] + inv["domains"]:
        if it["new"] and it["key"] not in notified:
            extra = f"（映像 {it['image']}）" if it.get("image") else ""
            if it["kind"] == "domain":
                extra = "（只做轉址或已設定忽略，不做外部檢查）" if it.get("skip") else "（已自動加入外部檢查）"
            fresh_new.append((it["key"], f"🆕 {it['label']} {it['show']}{extra}"))
    sent_times = [t for t in as_list(state.get("svc_new_sent")) if isinstance(t, int) and now_ts - t < 3600]
    state["svc_new_sent"] = sent_times

    def mark_new():
        sent_times.append(now_ts)
        for key, _ in fresh_new[:20]:
            notified[key] = now_ts

    if fresh_new and len(sent_times) >= NEW_NOTIFY_PER_HOUR:
        print(f"新服務通知已達每小時 {NEW_NOTIFY_PER_HOUR} 則上限，{len(fresh_new)} 個新服務稍後再通知")
    elif fresh_new:
        notify(state, "【看門狗】發現新服務\n" + "\n".join(line for _, line in fresh_new[:20])
               + "\n已自動納入監控，如需補充網址請告訴我。", on_sent=mark_new)
    for key in [k for k, t in notified.items() if not isinstance(t, int) or now_ts - t > NOTIFIED_KEEP]:
        del notified[key]
    for key in sorted(notified, key=notified.get)[:max(0, len(notified) - NOTIFIED_MAX)]:
        del notified[key]   # 數量上限：刪最舊的


def daily_report(state, now, plan, checks, inv, svc_ok, configured, pull_err):
    today = now.strftime("%Y-%m-%d")
    if not (HEARTBEAT_HOUR >= 0 and now.hour >= HEARTBEAT_HOUR and state.get("heartbeat") != today):
        return
    svc = state.get("svc") or {}
    bad = [n for n, s in checks.items() if s.get("alerted")] + [s.get("show") or k for k, s in svc.items() if s.get("alerted")]
    lines = [f"【看門狗】每日回報：{'全部正常' if not bad else '異常中：' + '、'.join(bad)}（{len(plan)} 項外部檢查）"]
    if svc_ok:
        its = [i for i in inv["items"] if i["kind"] != "problem"]
        n_bad = sum(1 for i in inv["items"] if i["status"] == "bad")
        n_warn = sum(1 for i in inv["items"] if i["status"] == "warn")
        lines.append(f"VM 上的服務：共 {len(its)} 個，異常 {n_bad} 個、需注意 {n_warn} 個；網域 {len(inv['domains'])} 個")
        lines.append("過去 24 小時新增：" + ("、".join(inv["added"]) or "無") + "；消失：" + ("、".join(inv["removed"]) or "無"))
        try:
            lines += faucet_lines(inv.get("faucets"))
        except Exception as e:  # noqa: BLE001  faucet 摘要出錯不能讓整則每日回報送不出去
            print(f"faucet 摘要錯誤：{type(e).__name__}", file=sys.stderr)
    elif configured:
        lines.append(f"VM 上的服務：A1 沒有回報服務清單（{pull_err}）")
    notify(state, "\n".join(lines), on_sent=lambda: state.update(heartbeat=today))


def main():
    RUN.update(started=time.monotonic(), tg_down=False)
    state = load_state()
    checks = state.get("checks") if isinstance(state.get("checks"), dict) else {}
    state["checks"] = checks
    now = datetime.now(TZ)
    now_ts, hm = int(time.time()), now.strftime("%H:%M")
    summary, results = [], []

    # --- 1. 拉取 A1 的服務清單（任何錯誤都當成拉不到，不影響第 2 步） ---
    configured, inv, pull_err = fetch_and_parse(now_ts)
    if inv is not None:
        # 記住最近一次的網域與額外網址：A1 整台停機拉不到清單時，網域照樣檢查（那正是最需要檢查的時候）
        state["svc_cache"] = {"domains": inv["domains"], "extra": inv["extra"]}
    cache = state.get("svc_cache") if isinstance(state.get("svc_cache"), dict) else {}
    fresh = inv is not None and pull_err is None

    # --- 2. 外部檢查：寫死的 + 清單裡的網域 + 額外網址 ---
    plan = build_plan(cache)
    outcomes = run_checks(plan)

    down, up, mark = [], [], []
    for p, (ok, detail, ms) in zip(plan, outcomes):
        name = p["name"]
        st = checks.get(name) if isinstance(checks.get(name), dict) else {"fails": 0, "alerted": False, "since": None}
        checks[name] = st
        st.setdefault("fails", 0)
        st.setdefault("alerted", False)
        results.append({"name": name, "ok": ok, "detail": detail, "ms": ms, "kind": p["kind"], "domain": p["domain"]})
        summary.append(f"{'OK ' if ok else 'NG '} {name}: {detail}" + (f" {ms}ms" if ms is not None else ""))
        since, fails = st.get("since") or hm, st.get("fails", 0) + 1
        event = track(st, not ok, hm)
        if event == "alert":
            down.append(f"🔴 {name} 異常（自 {since} 起連續 {fails} 次）：{detail}")
            mark.append(st)
        elif event == "recovered":
            up.append(f"✅ {name} 已恢復（{detail}）")
    active = {p["name"] for p in plan}
    for name in [n for n in checks if n not in active]:   # 網域從清單移除後，不再檢查
        if isinstance(checks[name], dict) and checks[name].get("alerted"):
            up.append(f"ℹ️ {name} 已不在檢查清單中，停止檢查")
        del checks[name]

    print(" ; ".join(summary))
    # 通知沒送成功（沒設定或 Telegram 暫時失敗）就不標記已警報，下一分鐘會再試
    if down:
        notify(state, "【看門狗】網站異常\n" + "\n".join(down) + "\n（來自站外檢查）",
               on_sent=lambda: [st.update(alerted=True) for st in mark])
    queue_info(state, up, now_ts)

    # --- 3. 服務清單：內容處理出錯也當成「拉不到清單」，state 與 status 一定會存檔 ---
    svc_ok = fresh
    if fresh:
        try:
            process_services(state, inv, hm, now_ts)
        except Exception as e:  # noqa: BLE001
            print("處理服務清單時發生錯誤：\n" + traceback.format_exc(limit=3), file=sys.stderr)
            svc_ok, pull_err = False, f"處理清單時發生錯誤（{type(e).__name__}）"
    pull = state.get("svc_pull") if isinstance(state.get("svc_pull"), dict) else {"fails": 0, "alerted": False, "since": None}
    state["svc_pull"] = pull
    if configured:
        since, fails = pull.get("since") or hm, pull.get("fails", 0) + 1
        event = track(pull, not svc_ok, hm)
        if event == "alert":
            notify(state, f"【看門狗】A1 沒有回報服務清單\n🔴 自 {since} 起連續 {fails} 次：{pull_err}\n"
                   "可能是 A1 停機、盤點程式停了，或私有網路不通。這段期間無法得知容器是否正常。",
                   on_sent=lambda: pull.update(alerted=True))
        elif event == "recovered":
            queue_info(state, ["✅ A1 的服務清單已恢復回報"], now_ts)

    # 恢復、移除這類告知訊息合併成一則送出（送不出去就留到下一分鐘）
    flush_info(state)

    # --- 4. 每日回報 ---
    try:
        daily_report(state, now, plan, checks, inv, svc_ok, configured, pull_err)
    except Exception:  # noqa: BLE001
        print("每日回報發生錯誤：\n" + traceback.format_exc(limit=3), file=sys.stderr)

    svc = state.get("svc") if isinstance(state.get("svc"), dict) else {}
    svc_status = {"configured": configured, "ok": svc_ok, "error": None if svc_ok else pull_err,
                  "fails": pull.get("fails", 0), "alerted": bool(pull.get("alerted")),
                  "list_updated": inv["updated"] if inv else None,
                  "alerting": [s.get("show") or k for k, s in svc.items() if isinstance(s, dict) and s.get("alerted")]}
    if svc_ok:
        svc_status.update(total=sum(1 for i in inv["items"] if i["kind"] != "problem"),
                          bad=sum(1 for i in inv["items"] if i["status"] == "bad"),
                          warn=sum(1 for i in inv["items"] if i["status"] == "warn"))
    print(f"服務清單：{'正常' if svc_ok else pull_err}")
    save_state(state)
    write_status(results, checks, svc_status)


if __name__ == "__main__":
    main()
