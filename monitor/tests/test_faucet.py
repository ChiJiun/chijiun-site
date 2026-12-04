#!/usr/bin/env python3
"""Faucet 領取狀況（faucet-report.py）與它在盤點、看門狗、每日回報中的處理的單元測試。

只用標準函式庫；journal 用假的 JSON 行，RPC 用本機的假伺服器，不連真的 RPC、不觸發任何 faucet。
執行：python3 -I -m unittest discover -s monitor/tests
"""
import calendar
import http.server
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


fr = load("faucet_report", "bin/faucet-report.py")
inv = load("service_inventory_f", "bin/service-inventory.py")
wd = load("watchdog_f", "watchdog/watchdog.py")
wd.TG_API = "http://127.0.0.1:9"      # 保險：這裡的測試不送 Telegram，就算誤送也只會打到本機不存在的埠

HOUR, DAY = 3600, 86400


def utc(s):
    """'2026-12-04 01:00:05' (UTC) → epoch 秒。"""
    return calendar.timegm(__import__("time").strptime(s, "%Y-%m-%d %H:%M:%S"))


NOW = utc("2026-12-04 06:00:00")          # 台北 12/04 14:00


def jline(ts, msg, inv_id="a"):
    return json.dumps({"__REALTIME_TIMESTAMP": str(ts * 1_000_000), "MESSAGE": msg, "_SYSTEMD_INVOCATION_ID": inv_id})


def entries(*rows):
    return fr.parse_journal_json("\n".join(jline(*r) for r in rows))


FAUCET = {f["key"]: f for f in fr.FAUCETS}


def show(unit, start, result="success", load="loaded", active="inactive", timer="active", timer_load="loaded"):
    """systemctl show 的結果：服務本身加上它的 timer（預設 timer 正常啟用）。"""
    t = unit.replace(".service", ".timer")
    return {unit: {"Id": unit, "LoadState": load, "ActiveState": active, "Result": result,
                   "ExecMainStartTimestamp": f"@{start}" if start else "", "ExecMainExitTimestamp": f"@{start + 30}" if start else ""},
            t: {"Id": t, "LoadState": timer_load, "ActiveState": timer if timer_load == "loaded" else "inactive"}}


def all_show(**starts):
    """全部 5 個排程都在、timer 都啟用；starts 指定某些排程的最近執行時間（key → epoch），其他沒有紀錄。"""
    out = {}
    for f in fr.FAUCETS:
        out.update(show(f["unit"], starts.get(f["key"])))
    return out


class JournalTest(unittest.TestCase):
    def test_parse_garbage_and_bytes(self):
        text = "\n".join([
            jline(100, "Index 0 claim confirmed: 0xabc"),
            "not json", "[]", "", "{\"MESSAGE\": 5, \"__REALTIME_TIMESTAMP\": \"1\"}",
            json.dumps({"MESSAGE": list("Index 1 claim confirmed: 0xdef".encode()) + [0xff], "__REALTIME_TIMESTAMP": "200000000"}),
            json.dumps({"MESSAGE": "x", "__REALTIME_TIMESTAMP": "nope"}),
            json.dumps({"MESSAGE": [1, "a"], "__REALTIME_TIMESTAMP": "1"}),
        ])
        got = fr.parse_journal_json(text)
        self.assertEqual([(t, m[:24]) for t, _, m in got], [(100, "Index 0 claim confirmed:"), (200, "Index 1 claim confirmed:")])
        self.assertEqual(fr.parse_journal_json(""), [])
        self.assertEqual(fr.parse_journal_json(None), [])

    def test_celo_outcomes(self):
        ok = [(NOW, f"Index {i} claim confirmed: 0x{i:02x}", "r1") for i in range(10)]
        ok.append((NOW, "Index 3 claim confirmed: 0x03", "r1"))             # 重複的 index 只算一次
        self.assertEqual(fr.summarize_runs("celo", entries(*ok)), [{"t": NOW, "ok": 10, "outcome": "成功"}])
        part = [(NOW, "Index 0 claim confirmed: 0x1", "r2"), (NOW + 5, "Batch incomplete: 1/10", "r2")]
        self.assertEqual(fr.summarize_runs("celo", entries(*part))[0]["outcome"], "部分成功")
        fail = [(NOW, "Batch incomplete: 0/10", "r3")]
        self.assertEqual(fr.summarize_runs("celo", entries(*fail)), [{"t": NOW, "ok": 0, "outcome": "失敗"}])
        auth = [(NOW, "FAUCET_AUTH_REQUIRED celo", "r4")]
        self.assertEqual(fr.summarize_runs("celo", entries(*auth))[0]["outcome"], "需要登入")
        self.assertEqual(fr.summarize_runs("celo", entries((NOW, "Starting...", "r5"))), [])   # 看不出結果不算
        self.assertEqual(fr.summarize_runs("celo", []), [])

    def test_google_and_sweep(self):
        g = fr.summarize_runs("google", entries((NOW - DAY, "Google Faucet confirmed 1 claim(s)", "g1"),
                                                (NOW, "Google Faucet already attempted today", "g2"),
                                                (NOW + 9, "x FAUCET_AUTH_REQUIRED y", "g3")))
        self.assertEqual([(r["ok"], r["outcome"]) for r in g], [(1, "成功"), (0, "已領過"), (0, "需要登入")])
        s = fr.summarize_runs("sweep", entries((NOW, "Index 0: confirmed 0xaa", "s1"), (NOW, "Index 1: confirmed 0xbb", "s1"),
                                               (NOW, "Index 2: no ETH above gas cost", "s1"),
                                               (NOW + DAY, "Index 0: no ETH above gas cost", "s2")))
        self.assertEqual([(r["ok"], r["outcome"]) for r in s], [(2, "成功"), (0, "成功")])

    def test_daily_counts_taipei_boundary(self):
        runs = [{"t": utc("2026-12-03 15:59:59"), "ok": 3, "outcome": "成功"},    # 台北 12/03 23:59:59
                {"t": utc("2026-12-03 16:00:00"), "ok": 10, "outcome": "成功"},   # 台北 12/04 00:00:00
                {"t": utc("2026-11-20 01:00:00"), "ok": 99, "outcome": "成功"}]   # 超過 7 天，不算
        got = fr.daily_counts(runs, NOW)
        self.assertEqual(len(got), 7)
        self.assertEqual(got[0]["date"], "2026-11-28")
        self.assertEqual(got[-1], {"date": "2026-12-04", "ok": 10})
        self.assertEqual(got[-2], {"date": "2026-12-03", "ok": 3})
        self.assertEqual(sum(d["ok"] for d in got), 13)

    def test_read_journal_no_permission(self):
        real = fr.run
        try:
            fr.run = lambda cmd, timeout=15: subprocess.CompletedProcess(
                cmd, 0, "", "No journal files were opened due to insufficient permissions.")
            self.assertEqual(fr.read_journal("celo-faucet.service"), (None, "沒有讀取系統日誌的權限"))
            fr.run = lambda cmd, timeout=15: subprocess.CompletedProcess(cmd, 0, "-- No entries --\n", "")
            self.assertEqual(fr.read_journal("celo-faucet.service"), ([], None))
        finally:
            fr.run = real


class SystemdTest(unittest.TestCase):
    def test_unix_ts_and_parse_show(self):
        self.assertEqual(fr.unix_ts("@1796346005"), 1796346005)
        self.assertIsNone(fr.unix_ts("@0"))
        self.assertIsNone(fr.unix_ts(""))
        self.assertIsNone(fr.unix_ts("n/a"))
        self.assertEqual(fr.unix_ts("Fri 2026-12-04 01:00:05 UTC"), utc("2026-12-04 01:00:05"))
        got = fr.parse_show("Id=a.service\nResult=success\n\nId=a.timer\nLastTriggerUSec=x\n\nnoequals\n")
        self.assertEqual(got["a.service"]["Result"], "success")
        self.assertEqual(got["a.timer"]["LastTriggerUSec"], "x")

    def test_judge(self):
        celo = FAUCET["celo"]
        t9 = utc("2026-12-04 01:00:00")                                # 台北 09:00
        ok = fr.judge(celo, show(celo["unit"], t9), NOW, [], False, t9 + 60)
        self.assertEqual((ok["status"], ok["outcome"], ok["claimed"], ok["daily"], ok["last_success"]), ("ok", "成功", None, None, t9 + 60))
        late = fr.judge(celo, show(celo["unit"], NOW - 27 * HOUR), NOW, [], False, None)
        self.assertEqual(late["status"], "bad")
        self.assertIn("27 小時沒有執行", late["note"])
        failed = fr.judge(celo, show(celo["unit"], t9, result="exit-code"), NOW, [], False, None)
        self.assertEqual((failed["status"], failed["outcome"]), ("warn", "失敗"))
        none = fr.judge(FAUCET["google"], {}, NOW, [], False, None)
        self.assertEqual(none["status"], "warn")
        self.assertIn("還沒有執行紀錄", none["note"])
        gone = fr.judge(celo, show(celo["unit"], None, result="", load="not-found"), NOW, [], False, None)
        self.assertEqual(gone["status"], "warn")
        chk = FAUCET["celo-check"]
        self.assertEqual(fr.judge(chk, show(chk["unit"], NOW - 21 * 60), NOW, [], False, None)["status"], "bad")
        self.assertEqual(fr.judge(chk, show(chk["unit"], NOW - 4 * 60), NOW, [], False, None)["status"], "ok")

    def test_judge_with_journal(self):
        celo = FAUCET["celo"]
        t9 = utc("2026-12-04 01:00:00")
        runs = [{"t": t9 + 2, "ok": 7, "outcome": "部分成功"}]
        got = fr.judge(celo, show(celo["unit"], t9), NOW, runs, True, None)
        self.assertEqual((got["outcome"], got["claimed"], got["status"]), ("部分成功", 7, "warn"))
        self.assertEqual(got["daily"][-1], {"date": "2026-12-04", "ok": 7})
        # journal 最後一次跟 systemd 的最後一次對不上（差太久）→ 不拿來冒充這次的結果
        old = [{"t": t9 - 2 * DAY, "ok": 10, "outcome": "成功"}]
        got = fr.judge(celo, show(celo["unit"], t9), NOW, old, True, None)
        self.assertEqual((got["outcome"], got["claimed"]), ("成功", None))
        auth = fr.judge(FAUCET["google"], show(FAUCET["google"]["unit"], NOW - 60),
                        NOW, [{"t": NOW - 58, "ok": 0, "outcome": "需要登入"}], True, None)
        self.assertEqual((auth["status"], auth["outcome"]), ("warn", "需要登入"))
        self.assertIn("重新登入", auth["note"])


class FakeRPC:
    """本機的假 JSON-RPC：路徑決定行為。/celo、/eth 正常；/wrong 回報別條鏈；/garbage 回傳亂碼；/err 回 500。"""

    def __init__(self):
        self.calls = []
        self.release = threading.Event()
        owner = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                owner.calls.append((self.path, body["method"]))
                chain = {"/celo": 11142220, "/eth": 11155111, "/wrong": 1}.get(self.path)
                if self.path == "/hang":          # 收了請求就不回（像 RPC 卡住）
                    owner.release.wait(30)
                    return
                if self.path == "/err":
                    self.send_response(500); self.end_headers(); return
                if self.path == "/garbage":
                    out = b"<html>"
                elif body["method"] == "eth_chainId":
                    out = json.dumps({"jsonrpc": "2.0", "id": 1, "result": hex(chain)}).encode()
                else:
                    out = json.dumps({"jsonrpc": "2.0", "id": 1, "result": hex(1_500_000_000_000_000_000)}).encode()
                self.send_response(200); self.send_header("Content-Length", str(len(out))); self.end_headers()
                self.wfile.write(out)

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.release.set()
        self.srv.shutdown()
        self.srv.server_close()


ADDR = "0x" + "ab" * 20


class BalanceTest(unittest.TestCase):
    def setUp(self):
        self.rpc = FakeRPC()
        self.chains = fr.CHAINS
        self.proxy = {k: os.environ.pop(k, None) for k in ("HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy")}
        os.environ["NO_PROXY"] = "127.0.0.1"

    def tearDown(self):
        fr.CHAINS = self.chains
        self.rpc.close()
        os.environ.pop("NO_PROXY", None)
        for k, v in self.proxy.items():
            if v is not None:
                os.environ[k] = v

    def chain(self, *paths, chain_id=11142220):
        return {"key": "c", "label": "C", "symbol": "C", "chain_id": chain_id, "rpc": [self.rpc.base + p for p in paths]}

    def test_query_balance_fallback(self):
        self.assertEqual(fr.query_balance(self.chain("/celo"), ADDR), (1_500_000_000_000_000_000, None))
        # 第一個回報錯的鏈、第二個壞掉、第三個正常 → 用第三個
        self.assertEqual(fr.query_balance(self.chain("/wrong", "/err", "/celo"), ADDR)[0], 1_500_000_000_000_000_000)
        self.assertNotIn(("/wrong", "eth_getBalance"), self.rpc.calls)   # 鏈不對就不查餘額
        wei, err = fr.query_balance(self.chain("/wrong"), ADDR)
        self.assertEqual((wei, err), (None, "RPC 回報的鏈不對"))
        wei, err = fr.query_balance(self.chain("/garbage", "/err"), ADDR)
        self.assertIsNone(wei)
        self.assertIn("查不到", err)

    def test_snapshots_and_summary_with_fake_rpc(self):
        fr.CHAINS = [dict(self.chain("/celo"), key="celo-sepolia", label="Celo Sepolia", symbol="CELO"),
                     dict(self.chain("/err", chain_id=11155111), key="eth-sepolia", label="Ethereum Sepolia", symbol="ETH")]
        snap = {"celo-sepolia": [[NOW - DAY, str(10 ** 18)]]}
        fr.take_snapshots(snap, ADDR, NOW)
        self.assertEqual(snap["celo-sepolia"][-1], [NOW, str(1_500_000_000_000_000_000)])
        self.assertEqual(snap["eth-sepolia"], [[NOW, None]])
        got = {b["chain"]: b for b in fr.balance_summary(snap, NOW)}
        self.assertEqual((got["celo-sepolia"]["balance"], got["celo-sepolia"]["change_24h"]), ("1.5", "+0.5"))
        self.assertIsNone(got["celo-sepolia"]["change_7d"])
        self.assertEqual((got["eth-sepolia"]["balance"], got["eth-sepolia"]["error"]), (None, "查不到"))


class SnapshotMathTest(unittest.TestCase):
    def test_fmt_amount(self):
        self.assertEqual(fr.fmt_amount(10 ** 18), "1")
        self.assertEqual(fr.fmt_amount(1_234_567_890_000_000_000), "1.2346")
        self.assertEqual(fr.fmt_amount(-5 * 10 ** 17), "-0.5")
        self.assertEqual(fr.fmt_amount(0), "0")
        self.assertEqual(fr.fmt_amount(1), "0")
        self.assertEqual(fr.fmt_amount(-1), "0")

    def test_take_snapshots_schedule(self):
        calls = []

        def q(chain, address):
            calls.append(chain["key"])
            return (None, "x") if chain["key"] == "eth-sepolia" else (42, None)

        snap = {"celo-sepolia": [[NOW - 9 * DAY, "1"], "junk", [NOW - 30 * 60, "5"]], "eth-sepolia": [[NOW - HOUR, "7"]]}
        fr.take_snapshots(snap, ADDR, NOW, query=q)
        self.assertEqual(calls, ["eth-sepolia"])                      # celo 30 分鐘前才查過
        self.assertEqual(snap["celo-sepolia"], [[NOW - 30 * 60, "5"]])  # 超過 8 天與格式不對的丟掉
        self.assertEqual(snap["eth-sepolia"][-1], [NOW, None])          # 查詢失敗也記一筆
        fr.take_snapshots(snap, None, NOW + HOUR, query=q)             # 沒有收款地址：不查，記失敗
        self.assertEqual(calls, ["eth-sepolia"])
        self.assertEqual(snap["celo-sepolia"][-1], [NOW + HOUR, None])

    def test_balance_summary(self):
        e18 = 10 ** 18
        snap = {"celo-sepolia": [[NOW - 7 * DAY + 5 * HOUR, str(1 * e18)],     # 7 天前 ±6 小時內
                                 [NOW - DAY - 3 * HOUR, str(2 * e18)],          # 24 小時前 ±2 小時之外
                                 [NOW - DAY + HOUR, str(3 * e18)],             # 24 小時前 ±2 小時內，最近的
                                 [NOW - 10 * 60, str(5 * e18)]],
                "eth-sepolia": [[NOW - DAY, str(e18)], [NOW - HOUR, None]]}     # 最近一次失敗
        got = {b["chain"]: b for b in fr.balance_summary(snap, NOW)}
        c = got["celo-sepolia"]
        self.assertEqual((c["balance"], c["change_24h"], c["change_7d"], c["checked"]), ("5", "+2", "+4", NOW - 10 * 60))
        e = got["eth-sepolia"]
        self.assertEqual((e["balance"], e["error"], e["change_24h"]), (None, "查不到", None))   # 不拿舊值冒充
        # 最近一次成功但已超過 2 小時 → 查不到；沒有任何快照 → 查不到
        got = {b["chain"]: b for b in fr.balance_summary({"celo-sepolia": [[NOW - 3 * HOUR, "1"]]}, NOW)}
        self.assertEqual(got["celo-sepolia"]["error"], "查不到")
        self.assertEqual(got["eth-sepolia"]["error"], "查不到")
        # 餘額變少要顯示負號
        down = {"celo-sepolia": [[NOW - DAY, str(3 * e18)], [NOW, str(e18)]]}
        self.assertEqual(fr.balance_summary(down, NOW)[0]["change_24h"], "-2")

    def test_beneficiary_and_build(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "b")
            for text, want in ((f"# x\nCELO_FAUCET_BENEFICIARY={ADDR}\n", ADDR), (f'CELO_FAUCET_BENEFICIARY="{ADDR}"', ADDR),
                               ("CELO_FAUCET_BENEFICIARY=0x123", None), ("OTHER=" + ADDR, None)):
                with open(p, "w", encoding="utf-8") as f:
                    f.write(text)
                self.assertEqual(fr.read_beneficiary(p), want)
            self.assertIsNone(fr.read_beneficiary(os.path.join(d, "missing")))
        out = fr.build(NOW, {}, "systemctl show 失敗", {"celo": None, "google": None, "sweep": None}, ADDR, {})
        self.assertEqual(out["address"], "0xabab…abab")
        self.assertNotIn(ADDR, json.dumps(out))                         # 不輸出完整地址
        self.assertFalse(out["journal"])
        self.assertIn("權限", out["journal_note"])
        self.assertEqual(len(out["faucets"]), len(fr.FAUCETS))
        self.assertEqual([b["error"] for b in out["balances"]], ["查不到", "查不到"])
        ok = fr.build(NOW, {}, None, {"celo": [], "google": [], "sweep": []}, ADDR, {})
        self.assertTrue(ok["journal"])
        self.assertIsNone(ok["journal_note"])


def report(now, **kw):
    r = fr.build(now, all_show(celo=utc("2026-12-04 01:00:00")), None,
                 {"celo": None, "google": None, "sweep": None}, ADDR,
                 {"celo-sepolia": [[now - DAY, str(10 ** 18)], [now, str(25 * 10 ** 17)]]})
    r.update(kw)
    return r


CFG = {"names": {}, "projects": {}, "ignore": [], "ignore_domains": [], "systemd": [], "extra_urls": []}


class InventoryFaucetTest(unittest.TestCase):
    def build(self, faucet):
        return inv.build(NOW, CFG, {}, [], None, [], None, [], faucet=faucet)

    def test_backward_compatible(self):
        old = inv.build(NOW, CFG, {}, [], None, [], None, [])
        self.assertIsNone(old["faucets"])
        with_f = self.build(report(NOW))
        self.assertEqual(set(with_f) - set(old), set())
        for k in old:
            if k not in ("faucets", "problems"):
                self.assertEqual(old[k], with_f[k], k)

    def test_section_and_problems(self):
        out = self.build(report(NOW))
        fc = out["faucets"]
        self.assertFalse(fc["stale"])
        self.assertEqual(fc["address"], "0xabab…abab")
        self.assertEqual(fc["balances"][0]["balance"], "2.5")
        self.assertEqual(fc["balances"][0]["change_24h"], "+1.5")
        # 其他 4 個排程沒有紀錄（warn），celo 準時 → 都不是 problems（不另外通知）
        self.assertEqual(out["problems"], [])
        late = report(NOW)
        late["faucets"][0].update(status="bad", note="已經 27 小時沒有執行", title="Celo\n\x1b[31m測試")
        out = self.build(late)
        self.assertEqual(out["problems"], [{"status": "bad", "name": "Faucet：Celo[31m測試", "note": "已經 27 小時沒有執行"}])

    def test_failed_run_not_duplicated(self):
        """執行失敗由既有的 systemd 服務異常處理，faucet 這邊只標注意，不再產生 problems。"""
        sh = all_show()
        sh.update(show("celo-faucet.service", utc("2026-12-04 01:00:00"), result="exit-code"))
        r = fr.build(NOW, sh, None,
                     {"celo": None, "google": None, "sweep": None}, ADDR, {})
        self.assertEqual(r["faucets"][0]["status"], "warn")
        self.assertEqual(self.build(r)["problems"], [])

    def test_stale_and_garbage(self):
        out = self.build(report(NOW - 21 * 60))
        self.assertTrue(out["faucets"]["stale"])
        self.assertEqual([p["name"] for p in out["problems"]], ["Faucet 報告"])
        for junk in (None, [], {"updated": "x"}, {"updated": NOW, "faucets": "x", "balances": [1, None]}):
            out = self.build(junk)
            self.assertEqual(out["problems"], [])
        self.assertEqual(self.build({"updated": NOW, "faucets": [5, {"status": "??"}]})["faucets"]["faucets"][0]["status"], "warn")

    def test_load_report(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "f.json")
            self.assertIsNone(inv.load_faucet_report(p))
            with open(p, "w", encoding="utf-8") as f:
                f.write("{bad")
            self.assertIsNone(inv.load_faucet_report(p))
            with open(p, "w", encoding="utf-8") as f:
                f.write(json.dumps({"updated": 1, "pad": "x" * 300_000}))
            self.assertIsNone(inv.load_faucet_report(p))
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"updated": 1}, f)
            self.assertEqual(inv.load_faucet_report(p), {"updated": 1})


class WatchdogFaucetTest(unittest.TestCase):
    def services(self, faucets):
        out = inv.build(NOW, CFG, {}, [], None, [], None, [], faucet=faucets)
        return json.dumps(out).encode()

    def test_parse_and_lines(self):
        r = report(NOW)
        r["faucets"][0].update(claimed=10, outcome="成功")
        r["faucets"][1].update(last_run=utc("2026-12-03 06:30:00"), outcome="已領過", claimed=0)
        got, err = wd.parse_services(self.services(r), NOW)
        self.assertIsNone(err)
        fc = got["faucets"]
        self.assertEqual([x["title"] for x in fc["faucets"]], [f["title"] for f in fr.FAUCETS if f["kind"] != "check"])
        lines = wd.faucet_lines(fc)
        self.assertEqual(len(lines), 2)
        self.assertIn("Celo 測試幣每日領取 12/04 09:00 成功 10/10", lines[0])
        self.assertIn("Google faucet 領取 Sepolia ETH 12/03 14:30 已領過 0/1", lines[0])
        self.assertIn("Ethereum Sepolia 歸集到收款地址 沒有紀錄 未知", lines[0])
        self.assertIn("Celo Sepolia 2.5 CELO（24h +1.5）", lines[1])
        self.assertIn("Ethereum Sepolia 查不到", lines[1])
        self.assertIn("不等於領到的數量", lines[1])
        got, _ = wd.parse_services(self.services(report(NOW - 30 * 60)), NOW)
        self.assertTrue(wd.faucet_lines(got["faucets"])[0].endswith("（報告過期）"))

    def test_old_services_json_has_no_faucet_lines(self):
        old = json.dumps({"updated": NOW, "containers": [], "systemd": [], "domains": []}).encode()
        got, err = wd.parse_services(old, NOW)
        self.assertIsNone(err)
        self.assertIsNone(got["faucets"])
        self.assertEqual(wd.faucet_lines(None), [])
        for junk in ("x", [], {"updated": "1"}, {"updated": 1, "faucets": "x", "balances": [None, 3]}):
            fc = wd.parse_faucets(junk)
            self.assertTrue(fc is None or fc["faucets"] == [])

    def test_daily_report_includes_faucet(self):
        got, _ = wd.parse_services(self.services(report(NOW)), NOW)
        sent, real, hour = [], wd.notify, wd.HEARTBEAT_HOUR
        try:
            wd.notify = lambda state, text, on_sent=None: sent.append(text)
            wd.HEARTBEAT_HOUR = 9
            from datetime import datetime
            wd.daily_report({}, datetime.fromtimestamp(NOW, wd.TZ), [], {}, got, True, True, None)
        finally:
            wd.notify, wd.HEARTBEAT_HOUR = real, hour
        self.assertEqual(len(sent), 1)
        self.assertIn("\nFaucet：Celo 測試幣每日領取 12/04 09:00 成功", sent[0])
        self.assertIn("\n收款地址餘額：", sent[0])

    def test_overdue_becomes_one_service_problem(self):
        r = report(NOW)
        r["faucets"][2].update(status="bad", note="已經 30 小時沒有執行")
        got, _ = wd.parse_services(self.services(r), NOW)
        probs = [i for i in got["items"] if i["kind"] == "problem"]
        self.assertEqual([(p["key"], p["status"]) for p in probs], [("problem:Faucet：Ethereum Sepolia 歸集到收款地址", "bad")])


class NoRecordAndTimerTest(unittest.TestCase):
    """B1：重開機後沒有執行紀錄、timer 停用或不見時要能通知；剛開機還在寬限內不誤報。"""

    def test_no_record_after_boot(self):
        g = FAUCET["google"]
        sh = show(g["unit"], None)
        long_ago = fr.judge(g, sh, NOW, [], False, None, boot=NOW - 30 * HOUR)
        self.assertEqual(long_ago["status"], "bad")
        self.assertIn("開機已 30 小時，仍然沒有任何執行紀錄", long_ago["note"])
        recent = fr.judge(g, sh, NOW, [], False, None, boot=NOW - 3 * HOUR)
        self.assertEqual(recent["status"], "warn")                    # 寬限內只標注意
        self.assertEqual(fr.judge(g, sh, NOW, [], False, None, boot=None)["status"], "warn")   # 讀不到開機時間
        chk = FAUCET["auth-check"]
        self.assertEqual(fr.judge(chk, show(chk["unit"], None), NOW, [], False, None, boot=NOW - 10 * 60)["status"], "warn")
        self.assertEqual(fr.judge(chk, show(chk["unit"], None), NOW, [], False, None, boot=NOW - 21 * 60)["status"], "bad")
        # systemctl show 讀不到（show 是空的）時不能因此全部判異常
        self.assertEqual(fr.judge(g, {}, NOW, [], False, None, boot=NOW - 30 * HOUR)["status"], "warn")

    def test_timer_disabled_or_missing(self):
        c = FAUCET["celo"]
        t9 = utc("2026-12-04 01:00:00")
        off = fr.judge(c, show(c["unit"], t9, timer="inactive"), NOW, [], False, None, boot=NOW - DAY)
        self.assertEqual(off["status"], "bad")
        self.assertIn("timer）沒有啟用（inactive）", off["note"])
        gone = fr.judge(c, show(c["unit"], t9, timer_load="not-found"), NOW, [], False, None)
        self.assertEqual(gone["status"], "bad")
        self.assertIn("找不到它的排程", gone["note"])
        # 服務與 timer 都不在（整個被移除）：維持「找不到」注意
        removed = fr.judge(c, show(c["unit"], None, result="", load="not-found", timer_load="not-found"), NOW, [], False, None)
        self.assertEqual(removed["status"], "warn")
        # 正在執行時不因 timer 狀態誤報
        running = fr.judge(c, show(c["unit"], t9, active="activating", timer="inactive"), NOW, [], False, None)
        self.assertEqual(running["status"], "ok")

    def test_with_record_unchanged(self):
        c = FAUCET["celo"]
        t9 = utc("2026-12-04 01:00:00")
        for boot in (None, NOW - HOUR, NOW - 30 * DAY):
            got = fr.judge(c, show(c["unit"], t9), NOW, [], False, None, boot=boot)
            self.assertEqual((got["status"], got["note"]), ("ok", ""))

    def test_inventory_problem(self):
        r = fr.build(NOW, all_show(celo=utc("2026-12-04 01:00:00"), sweep=utc("2026-12-04 01:25:00"),
                                   **{"celo-check": NOW - 60, "auth-check": NOW - 60}),
                     None, {"celo": None, "google": None, "sweep": None}, ADDR, {}, boot=NOW - 2 * DAY)
        out = inv.build(NOW, CFG, {}, [], None, [], None, [], faucet=r)
        self.assertEqual([p["name"] for p in out["problems"]], ["Faucet：Google faucet 領取 Sepolia ETH"])

    def test_boot_time(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "uptime")
            with open(p, "w", encoding="ascii") as f:
                f.write("3600.12 100.00\n")
            self.assertEqual(fr.boot_time(NOW, p), NOW - 3600)
            with open(p, "w", encoding="ascii") as f:
                f.write("garbage")
            self.assertIsNone(fr.boot_time(NOW, p))
            self.assertIsNone(fr.boot_time(NOW, os.path.join(d, "missing")))


class RobustnessTest(unittest.TestCase):
    def test_bad_snapshot_file(self):
        """S3：快照檔內容型別不對不能讓程式崩潰。"""
        for snap in ({"celo-sepolia": [[NOW, "abc"]]}, {"celo-sepolia": 5}, {"celo-sepolia": [[True, "1"], [NOW, -1], [NOW, 1.5]]},
                     {"celo-sepolia": [["x", "1"], [NOW, "1" * 200]]}, {"_addr": 5}):
            got = fr.balance_summary(snap, NOW)
            self.assertEqual(got[0]["error"], "查不到", snap)
            fr.take_snapshots(dict(snap), ADDR, NOW, query=lambda c, a: (7, None))
        self.assertEqual(fr.valid_rows([[NOW, 5], [NOW - 1, None], [NOW, "12"]]), [[NOW - 1, None], [NOW, "5"], [NOW, "12"]])

    def test_address_change_resets_snapshots(self):
        """S9：收款地址換掉後不跨地址相減。"""
        q = lambda c, a: (2 * 10 ** 18, None)  # noqa: E731
        snap = fr.take_snapshots({"celo-sepolia": [[NOW - DAY, str(10 ** 18)]]}, ADDR, NOW - 1, query=q)   # 舊格式沒有 _addr：沿用
        self.assertEqual(len(snap["celo-sepolia"]), 2)
        self.assertEqual(snap["_addr"], fr.addr_tag(ADDR))
        self.assertNotIn(ADDR.lower()[2:], json.dumps(snap))            # 不存地址本身
        other = "0x" + "cd" * 20
        snap = fr.take_snapshots(snap, other, NOW + HOUR, query=q)
        self.assertEqual(snap["celo-sepolia"], [[NOW + HOUR, str(2 * 10 ** 18)]])
        self.assertIsNone(fr.balance_summary(snap, NOW + HOUR)[0]["change_24h"])
        # 地址讀不到時不清掉舊快照
        kept = fr.take_snapshots(snap, None, NOW + 3 * HOUR, query=q)
        self.assertEqual(len(kept["celo-sepolia"]), 2)

    def test_sliding_grouping(self):
        """S4：沒有 invocation ID 的訊息用滑動分組。"""
        cross = entries((utc("2026-12-04 01:09:50"), "Index 0 claim confirmed: 0x1", ""),
                        (utc("2026-12-04 01:10:10"), "Index 1 claim confirmed: 0x2", ""))   # 跨 10 分鐘邊界，同一次
        self.assertEqual([(r["ok"], r["outcome"]) for r in fr.summarize_runs("celo", cross)], [(2, "成功")])
        two = entries((utc("2026-12-04 01:00:00"), "Google Faucet confirmed 1 claim(s)", ""),
                      (utc("2026-12-04 01:06:00"), "Google Faucet already attempted today", ""))  # 同 10 分鐘區間、兩次
        self.assertEqual([r["outcome"] for r in fr.summarize_runs("google", two)], ["成功", "已領過"])
        mixed = entries((NOW, "Google Faucet confirmed 1 claim(s)", "inv1"),
                        (NOW + 30, "Google Faucet already attempted today", ""))
        self.assertEqual(len(fr.summarize_runs("google", mixed)), 2)

    def test_celo_api_key_401(self):
        got = fr.summarize_runs("celo", entries((NOW, "Faucet HTTP 401 Unauthorized", "c1")))
        self.assertEqual(got[0]["outcome"], "需要登入")

    def test_journal_hint_without_error(self):
        """S5：journalctl 結束碼 0、只在 stderr 提示看不到別人的日誌 → 當成沒有權限。"""
        real = fr.run
        try:
            fr.run = lambda cmd, timeout=15: subprocess.CompletedProcess(
                cmd, 0, "", "Hint: You are currently not seeing messages from other users and the system.\n")
            self.assertEqual(fr.read_journal("celo-faucet.service"), (None, "沒有讀取系統日誌的權限"))
        finally:
            fr.run = real

    def test_journal_export(self):
        lines = [json.dumps({"__REALTIME_TIMESTAMP": str(NOW * 10 ** 6), "MESSAGE": f"Index {i} claim confirmed: 0x{i}",
                             "_SYSTEMD_INVOCATION_ID": "c1", "_SYSTEMD_UNIT": "celo-faucet.service"}) for i in range(3)]
        lines.append(json.dumps({"__REALTIME_TIMESTAMP": str(NOW * 10 ** 6), "MESSAGE": "Google Faucet confirmed 1 claim(s)",
                                 "_SYSTEMD_INVOCATION_ID": "g1", "_SYSTEMD_UNIT": "google-sepolia-claim.service"}))
        real = fr.read_journal
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "journal.json")
            with open(p, "w", encoding="utf-8") as f:
                f.write("\n".join(lines))
            os.utime(p, (NOW - 60, NOW - 60))
            try:
                fr.read_journal = lambda *a, **k: self.fail("有匯出檔時不應該再跑 journalctl")
                journals, src = fr.collect_journals(NOW, p, __import__("time").monotonic() + 10)
            finally:
                fr.read_journal = real
            self.assertEqual(src, "export")
            self.assertEqual([len(journals[k]) for k in ("celo", "google", "sweep")], [3, 1, 0])
            out = fr.build(NOW, all_show(celo=NOW - 10), None, journals, ADDR, {}, journal_source=src)
            self.assertTrue(out["journal"])
            self.assertEqual(out["journal_source"], "export")
            self.assertEqual(out["faucets"][0]["claimed"], 3)
            # 太舊的匯出檔不用 → 改跑 journalctl（這裡模擬沒權限）
            os.utime(p, (NOW - 3600, NOW - 3600))
            try:
                fr.read_journal = lambda unit, timeout=20: (None, "沒有讀取系統日誌的權限")
                journals, src = fr.collect_journals(NOW, p, __import__("time").monotonic() + 10)
            finally:
                fr.read_journal = real
            self.assertEqual((src, journals), ("journalctl", {"celo": None, "google": None, "sweep": None}))
            self.assertIsNone(fr.read_journal_export(os.path.join(d, "missing"), NOW))


class MainBudgetTest(unittest.TestCase):
    """S1：RPC 卡住時整次執行仍在預算內結束，而且有寫出 faucet.json 與失敗的快照。"""

    def setUp(self):
        self.rpc = FakeRPC()
        self.dir = tempfile.TemporaryDirectory()
        self.saved = {k: getattr(fr, k) for k in ("CHAINS", "collect_units", "read_journal", "read_beneficiary", "boot_time",
                                                  "take_snapshots")}
        self.env = {k: os.environ.get(k) for k in ("STATE_DIRECTORY", "RUNTIME_DIRECTORY", "NO_PROXY")}
        os.environ.update(STATE_DIRECTORY=self.dir.name, RUNTIME_DIRECTORY=self.dir.name, NO_PROXY="127.0.0.1")
        fr.CHAINS = [{"key": k, "label": k, "symbol": "X", "chain_id": 1, "rpc": [self.rpc.base + "/hang", self.rpc.base + "/hang"]}
                     for k in ("celo-sepolia", "eth-sepolia")]
        fr.collect_units = lambda timeout=10: (all_show(), None)
        fr.read_journal = lambda unit, since_days=8, timeout=20: (None, "沒有讀取系統日誌的權限")
        fr.read_beneficiary = lambda: ADDR
        fr.boot_time = lambda now: None

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(fr, k, v)
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.rpc.close()
        self.dir.cleanup()

    def read(self, name):
        with open(os.path.join(self.dir.name, name), encoding="utf-8") as f:
            return json.load(f)

    def test_hanging_rpc_within_budget(self):
        import time
        t = time.monotonic()
        fr.main(run_budget=8, rpc_budget=2)
        took = time.monotonic() - t
        self.assertLess(took, 6)                 # RPC 預算 2 秒＋其他步驟；不會等到單次 8 秒×4
        out = self.read("faucet.json")
        self.assertEqual([b["error"] for b in out["balances"]], ["查不到", "查不到"])
        snap = self.read("faucet-balances.json")
        self.assertEqual([snap[k][-1][1] for k in ("celo-sepolia", "eth-sepolia")], [None, None])   # 失敗也記一筆，不會每 5 分鐘重查

    def test_writes_report_before_rpc(self):
        class Killed(BaseException):
            pass

        def boom(*a, **k):
            raise Killed()

        fr.take_snapshots = boom
        with self.assertRaises(Killed):
            fr.main(run_budget=8, rpc_budget=2)
        out = self.read("faucet.json")            # 查餘額前就寫好了
        self.assertEqual(len(out["faucets"]), len(fr.FAUCETS))


class FixesInDownstreamTest(unittest.TestCase):
    def test_stale_keeps_problems(self):
        """S7：報告過期時保留原本的異常，另外加「Faucet 報告」。"""
        r = report(NOW - 30 * 60)
        r["faucets"][1].update(status="bad", note="x")
        out = inv.build(NOW, CFG, {}, [], None, [], None, [], faucet=r)
        self.assertEqual([p["name"] for p in out["problems"]], ["Faucet：Google faucet 領取 Sepolia ETH", "Faucet 報告"])

    def test_out_of_range_timestamp(self):
        """S8：時間戳超出範圍不能讓每日回報整則送不出去。"""
        r = report(NOW)
        r["faucets"][0]["last_run"] = 10 ** 20
        r["faucets"][1]["last_run"] = -5
        r["faucets"][2]["last_run"] = 10 ** 11
        raw = json.dumps(inv.build(NOW, CFG, {}, [], None, [], None, [], faucet=r)).encode()
        got, _ = wd.parse_services(raw, NOW)
        self.assertEqual([x["last_run"] for x in got["faucets"]["faucets"]], [None, None, None])
        self.assertIn("沒有紀錄", wd.faucet_lines(got["faucets"])[0])
        sent, real = [], wd.notify
        try:
            wd.notify = lambda state, text, on_sent=None: sent.append(text)
            from datetime import datetime
            wd.HEARTBEAT_HOUR, hour = 9, wd.HEARTBEAT_HOUR
            wd.daily_report({}, datetime.fromtimestamp(NOW, wd.TZ), [], {}, got, True, True, None)
        finally:
            wd.notify, wd.HEARTBEAT_HOUR = real, hour
        self.assertEqual(len(sent), 1)


if __name__ == "__main__":
    sys.exit(unittest.main(verbosity=1))
