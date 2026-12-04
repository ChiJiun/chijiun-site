#!/usr/bin/env python3
"""服務自動盤點的單元測試（只用標準函式庫，不需要 Docker 或網路）。

執行：python3 monitor/tests/test_services.py
"""
import importlib.util
import json
import os
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True   # 不要在 repo 裡留下 __pycache__
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


inv = load("service_inventory", "bin/service-inventory.py")
wd = load("watchdog", "watchdog/watchdog.py")


def guard_telegram(mod):
    """測試期間絕不連到真的 Telegram：預設網址改成本機不存在的埠，而且真正送出前檢查網址只能是本機。
    要在記下 ORIGINAL 之前做，測試結束「還原」時還原的也是這個安全的版本。"""
    mod.TG_API = "http://127.0.0.1:9"
    real_post = mod._post_telegram

    def post(url, *a, **kw):
        if not url.startswith("http://127.0.0.1:"):
            raise AssertionError("測試想連到本機以外的 Telegram 網址")
        return real_post(url, *a, **kw)

    mod._post_telegram = post


guard_telegram(wd)
# 流程測試會替換這些函式；先記下原本的，測試結束時還原，其他測試才能測真的實作
PATCHED = ("STATE_DIR", "STATE_FILE", "HEARTBEAT_HOUR", "fetch_services_raw", "check", "check_alive",
           "send_telegram", "host_stats", "TIMEOUT", "CHECKS_DEADLINE", "SVC_KEY", "SVC_KNOWN_HOSTS",
           "TG_API", "RUN_BUDGET", "TG_SEND_MAX", "TG_MIN_LEFT", "SAVE_RESERVE", "_post_telegram",
           "daily_report", "parse_services")
ORIGINAL = {k: getattr(wd, k) for k in PATCHED}
TG_ENV = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")
REAL_TIME = wd.time.time

FAKE_HASH = "$2a$14$abcdefghijklmnopqrstuuJ8dC1F0eXAMPLEhashEXAMPLEhashEXAMPLE"
CADDYFILE = """
{
	metrics {
		per_host
	}
}
(site) {
	root * /var/www/chijiun/site
	file_server
}
chijiun.com, www.chijiun.com {
	tls internal
	import site
}
:80 {
	import site
}
stats.chijiun.com {
	tls internal
	route {
		basic_auth {
			admin %s
		}
		reverse_proxy 127.0.0.1:8100 {
			header_up X-Forwarded-For {http.request.header.CF-Connecting-IP}
		}
	}
}
netdata.chijiun.com {
	tls internal
	route {
		abort @not_cloudflare
		redir https://monitor.chijiun.com/netdata/ permanent   # 只轉址
	}
}
https://dev.chijiun.com:443 {
	reverse_proxy 127.0.0.1:7676
}
""" % FAKE_HASH


def container(name, **kw):
    base = {"name": "/" + name, "image": name + ":latest", "project": "", "service": "", "state": "running",
            "exit": 0, "started": "2026-11-16T12:00:00.123456789Z", "health": None,
            "restart": "unless-stopped", "restarts": 0, "ports": {}}
    base.update(kw)
    return base


CFG = {"names": {"a": {"title": "服務 A", "desc": "說明"}}, "projects": {}, "ignore": ["skip-*"],
       "ignore_domains": ["www.chijiun.com"], "systemd": [], "extra_urls": []}
T0 = 1_800_000_000


def build(now, state, containers, domains=(), units=()):
    return inv.build(now, CFG, state, containers, None, list(domains), None, list(units))


class CaddyfileTest(unittest.TestCase):
    def test_sites(self):
        sites = inv.parse_caddyfile(CADDYFILE)
        by = {h: s for s in sites for h in s["hosts"]}
        self.assertEqual(sorted(by), ["chijiun.com", "dev.chijiun.com", "netdata.chijiun.com", "stats.chijiun.com", "www.chijiun.com"])
        self.assertTrue(by["netdata.chijiun.com"]["redirect_only"])
        self.assertFalse(by["chijiun.com"]["redirect_only"])
        self.assertEqual(by["stats.chijiun.com"]["upstream_ports"], [8100])
        self.assertEqual(by["dev.chijiun.com"]["upstream_ports"], [7676])

    def test_hash_never_leaks(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "Caddyfile")
            with open(p, "w", encoding="utf-8") as f:
                f.write(CADDYFILE)
            domains, err = inv.collect_domains(p)
        self.assertIsNone(err)
        state = {}
        out = build(T0, state, [container("stats-ai", ports={"8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8100"}]})], domains)
        text = json.dumps(out) + json.dumps(state)
        self.assertNotIn("$2a$", text)
        self.assertNotIn("admin", text)
        stats = next(d for d in out["domains"] if d["name"] == "stats.chijiun.com")
        self.assertEqual(stats["targets"], ["stats-ai"])
        www = next(d for d in out["domains"] if d["name"] == "www.chijiun.com")
        self.assertTrue(www["ignored"])

    def test_missing_caddyfile_keeps_last_domains(self):
        state = {}
        build(T0, state, [], [{"name": "a.example.com", "redirect_only": True, "upstream_ports": []}])
        out = inv.build(T0 + 60, CFG, state, [], None, None, "讀不到 Caddyfile：PermissionError", [])
        self.assertEqual([d["name"] for d in out["domains"]], ["a.example.com"])
        self.assertTrue(out["domains"][0]["redirect_only"])
        self.assertEqual(out["problems"][0]["status"], "warn")


class InventoryTest(unittest.TestCase):
    def test_first_run_is_baseline(self):
        state = {}
        out = build(T0, state, [container("a"), container("b"), container("skip-me")])
        self.assertEqual([c["name"] for c in out["containers"]], ["a", "b"])
        self.assertTrue(all(c["baseline"] and not c["new"] for c in out["containers"]))
        self.assertEqual(out["containers"][0]["title"], "服務 A")
        self.assertEqual(out["digest"]["added"], [])
        self.assertEqual(out["summary"]["new"], 0)

    def test_new_needs_15_minutes_then_not_new_after_7_days(self):
        state = {}
        build(T0, state, [container("a")])
        for i in range(1, 16):                           # 第 1～15 次看到（0～14 分鐘）：還沒確認
            out = build(T0 + 60 * i, state, [container("a"), container("zz")])
            self.assertFalse(out["containers"][1]["new"], i)
            self.assertEqual(out["digest"]["added"], [])
            self.assertEqual(out["summary"]["new"], 0)
        out = build(T0 + 60 * 16, state, [container("a"), container("zz")])   # 連續存在 15 分鐘：確認
        zz = out["containers"][1]
        self.assertTrue(zz["new"] and not zz["baseline"])
        self.assertEqual([x["name"] for x in out["digest"]["added"]], ["zz"])
        self.assertEqual(zz["first_seen"], T0 + 60)
        out = build(T0 + 8 * 86400, state, [container("a"), container("zz")])
        self.assertFalse(out["containers"][1]["new"])
        self.assertEqual(out["digest"]["added"], [])

    def test_short_lived_never_new(self):
        """B3：只出現 1～2 次就消失的（docker run --rm 之類）不能標新發現，也不進摘要。"""
        for runs in (1, 2):
            state = {}
            build(T0, state, [container("a")])
            t = T0
            for _ in range(runs):
                t += 60
                out = build(t, state, [container("a"), container("tmp")])
                self.assertFalse(any(c["new"] for c in out["containers"]))
            for _ in range(5):
                t += 60
                out = build(t, state, [container("a")])
            self.assertEqual(out["digest"], {"window_hours": 24, "added": [], "removed": []})
            self.assertNotIn("container:tmp", state["items"])        # 沒確認過的直接忘掉
            self.assertEqual(state["events"], [])

    def test_new_needs_consecutive_runs(self):
        state = {}
        build(T0, state, [container("a")])
        # 每 10 分鐘中斷一次：累計早就超過 15 分鐘，但從沒「連續」15 分鐘
        t = T0
        for _ in range(4):
            for _ in range(10):
                t += 60
                out = build(t, state, [container("a"), container("x")])
                self.assertEqual(out["summary"]["new"], 0)
            t += 60
            build(t, state, [container("a")])
        for _ in range(16):
            t += 60
            out = build(t, state, [container("a"), container("x")])
        self.assertEqual(out["summary"]["new"], 1)

    def test_twmc_random_name_containers_never_new(self):
        """實際案例：A1 排程每天用 docker run --rm 啟動隨機名稱的 twmc 容器。
        2026-11 狀態檔紀錄的「最後看到－第一次看到」是 0、60、61、121、122、182、183、303 秒，
        過去會觸發「發現新服務」。重播這些存活時間：都不能標新發現、不進摘要、不留紀錄。"""
        state = {}
        build(T0, state, [container("a")])
        t = T0
        spans = [0, 60, 61, 121, 122, 182, 183, 303, 600]      # 再多一個 10 分鐘的，留安全餘量
        for n, span in enumerate(spans):
            name = f"random_name_{n}"
            for k in range(span // 60 + 1):                       # 每分鐘盤點一次，存活期間都看得到
                t += 60
                out = build(t, state, [container("a"), container(name, image="twmc:latest", restart="no")])
                self.assertEqual(out["summary"]["new"], 0, (name, k))
            for _ in range(4):
                t += 60
                out = build(t, state, [container("a")])
        self.assertEqual(out["digest"], {"window_hours": 24, "added": [], "removed": []})
        self.assertEqual(sorted(state["items"]), ["container:a"])
        self.assertEqual(state["events"], [])
        # 存在超過門檻的照樣是新服務（例如真的新部署的常駐容器）
        for _ in range(17):
            t += 60
            out = build(t, state, [container("a"), container("real-new")])
        self.assertEqual([c["name"] for c in out["containers"] if c["new"]], ["real-new"])

    def test_baseline_per_kind_when_docker_down_first(self):
        """B4：第一次讀不到 Docker，下一次恢復時既有容器要當成基準，不是新服務。"""
        state = {}
        unit = {"name": "devspace.service", "load": "loaded", "active": "active", "sub": "running",
                "enabled": "enabled", "restart_count": 0, "started_at": T0}
        out = inv.build(T0, CFG, state, None, "docker ps 失敗", [{"name": "a.example.com"}], None, [unit])
        self.assertNotIn("container", state["baseline_kinds"])
        self.assertIn("systemd", state["baseline_kinds"])
        for i in (1, 2, 3, 4):
            out = build(T0 + 60 * i, state, [container("a"), container("b")], [{"name": "a.example.com"}], [unit])
            self.assertTrue(all(c["baseline"] and not c["new"] for c in out["containers"]))
            self.assertEqual(out["digest"]["added"], [])
        out = build(T0 + 300, state, [container("a"), container("b"), container("c")], [{"name": "a.example.com"}], [unit])
        for _ in range(16):
            out = build(out["updated"] + 60, state, [container("a"), container("b"), container("c")],
                        [{"name": "a.example.com"}], [unit])
        self.assertEqual([c["name"] for c in out["containers"] if c["new"]], ["c"])   # 之後才出現的照樣是新發現

    def test_baseline_per_kind_caddy_and_systemd_down_first(self):
        state = {}
        inv.build(T0, CFG, state, [container("a")], None, None, "讀不到 Caddyfile", None, "systemctl show 失敗")
        self.assertEqual(sorted(state["baseline_kinds"]), ["container"])
        unit = {"name": "x.service", "load": "loaded", "active": "active", "sub": "running",
                "enabled": "enabled", "restart_count": 0, "started_at": T0}
        for i in (1, 2, 3, 4):
            out = build(T0 + 60 * i, state, [container("a")], [{"name": "a.example.com"}], [unit])
            self.assertEqual(out["summary"]["new"], 0)
            self.assertEqual(out["digest"]["added"], [])

    def test_legacy_state_migration(self):
        """A1 線上的舊格式狀態檔（有 baseline_at、沒有 baseline_kinds／confirmed）遷移後：
        既有項目不變成新發現、已是新發現的維持、已消失的仍是消失。"""
        bt = T0 - 5 * 86400
        legacy = {"version": 1, "baseline_at": bt, "items": {
            "container:old": {"first_seen": bt, "baseline": True, "missing": 0, "last_seen": T0 - 60, "streak": 0,
                              "restarts": 0, "inc_times": []},
            "container:fresh-1": {"first_seen": bt + 3600, "baseline": False, "missing": 0, "last_seen": T0 - 60,
                                  "streak": 0, "restarts": 0, "inc_times": []},
            "container:gone": {"first_seen": bt, "baseline": True, "missing": 3, "last_seen": bt + 100,
                               "gone_since": bt + 300},
            "systemd:devspace.service": {"first_seen": bt, "baseline": True, "missing": 0, "last_seen": T0 - 60},
            "domain:chijiun.com": {"first_seen": bt, "baseline": True, "missing": 0, "last_seen": T0 - 60},
        }, "events": [{"t": bt + 3600, "type": "added", "kind": "container", "name": "fresh-1"}]}
        state = json.loads(json.dumps(legacy))
        unit = {"name": "devspace.service", "load": "loaded", "active": "active", "sub": "running",
                "enabled": "enabled", "restart_count": 0, "started_at": T0}
        out = build(T0, state, [container("old"), container("fresh-1")], [{"name": "chijiun.com"}], [unit])
        self.assertEqual(state["baseline_kinds"], {"container": bt, "systemd": bt, "domain": bt})
        self.assertEqual([c["name"] for c in out["containers"] if c["new"]], ["fresh-1"])
        self.assertFalse(out["systemd"][0]["new"] or out["domains"][0]["new"])
        self.assertEqual(out["summary"]["new"], 1)
        self.assertEqual(len(state["events"]), 1)                      # 沒有新增任何事件
        self.assertEqual(out["baseline_at"], bt)
        self.assertTrue(state["items"]["container:gone"]["gone_since"])
        # 再跑一次（已是新格式）結果相同
        out = build(T0 + 60, state, [container("old"), container("fresh-1")], [{"name": "chijiun.com"}], [unit])
        self.assertEqual(out["summary"]["new"], 1)
        self.assertEqual(len(state["events"]), 1)

    def test_gone_needs_three_runs_and_return_is_not_new(self):
        state = {}
        build(T0, state, [container("a"), container("b")])
        for i in (1, 2):
            out = build(T0 + 60 * i, state, [container("a")])
            self.assertEqual(out["digest"]["removed"], [])
        out = build(T0 + 180, state, [container("a")])
        self.assertEqual([x["name"] for x in out["digest"]["removed"]], ["b"])
        out = build(T0 + 240, state, [container("a"), container("b")])
        b = out["containers"][1]
        self.assertFalse(b["new"])                      # 回來的不算新發現
        self.assertEqual(out["digest"], {"window_hours": 24, "added": [], "removed": []})

    def test_short_gap_is_not_gone(self):
        state = {}
        build(T0, state, [container("a")])
        build(T0 + 60, state, [])
        out = build(T0 + 120, state, [container("a")])
        self.assertEqual(out["digest"]["removed"], [])
        self.assertFalse(out["containers"][0]["new"])

    def test_systemd_unavailable_is_none_not_empty(self):
        """N10：systemctl 失敗時回傳 None，不是空清單；不會被當成服務消失。"""
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "x.service"), "w").close()
            units, err = inv.collect_systemd({"systemd": []}, d, show=lambda u: None)
            self.assertIsNone(units)
            self.assertTrue(err)
            units, err = inv.collect_systemd({"systemd": []}, os.path.join(d, "nope"))
            self.assertIsNone(units)
        state = {}
        unit = {"name": "x.service", "load": "loaded", "active": "active", "sub": "running",
                "enabled": "enabled", "restart_count": 0, "started_at": T0}
        build(T0, state, [], units=[unit])
        for i in (1, 2, 3, 4):
            out = inv.build(T0 + 60 * i, CFG, state, [], None, [], None, None, "systemctl show 失敗")
        self.assertEqual(out["problems"][0]["name"], "systemd")
        self.assertEqual(state["events"], [])
        self.assertEqual(state["items"]["systemd:x.service"]["missing"], 0)

    def test_transient_container_not_in_digest(self):
        state = {}
        build(T0, state, [container("a")])
        build(T0 + 60, state, [container("a"), container("zz")])
        for i in (2, 3, 4):
            out = build(T0 + 60 * i, state, [container("a")])
        self.assertEqual(out["digest"], {"window_hours": 24, "added": [], "removed": []})

    def test_status_rules(self):
        cases = [
            (container("x", state="exited", exit=137), "bad"),
            (container("x", state="restarting"), "bad"),
            (container("x", health="unhealthy"), "bad"),
            (container("x", health="healthy"), "ok"),
            (container("x", state="exited", exit=0, restart="no"), "ok"),
            (container("x", state="exited", exit=1, restart="no"), "warn"),
            (container("x", state="exited", exit=0, restart="on-failure"), "ok"),
            (container("x", state="exited", exit=2, restart="on-failure"), "bad"),
            (container("x", state="exited", exit=0, restart="always"), "bad"),
            (container("x", state="paused"), "warn"),
        ]
        for raw, want in cases:
            out = build(T0, {}, [raw])
            self.assertEqual(out["containers"][0]["status"], want, raw)

    def test_health_starting_grace(self):
        started = "2026-11-16T12:00:00Z"
        t = inv.parse_time(started)
        c = container("x", health="starting", started=started)
        self.assertEqual(build(t + 200, {}, [c])["containers"][0]["status"], "ok")
        self.assertEqual(build(t + 400, {}, [c])["containers"][0]["status"], "warn")

    def test_restart_count(self):
        state = {}
        st = lambda n, t: build(t, state, [container("x", restarts=n)])["containers"][0]["status"]  # noqa: E731
        self.assertEqual(st(5, T0), "ok")               # 第一次看到：5 是基準，不算增加
        self.assertEqual(st(6, T0 + 60), "warn")        # 增加一次
        self.assertEqual(st(7, T0 + 120), "bad")        # 連續增加
        self.assertEqual(st(7, T0 + 180), "warn")       # 停止增加，15 分鐘內仍提醒
        self.assertEqual(st(7, T0 + 120 + 16 * 60), "ok")
        self.assertEqual(st(0, T0 + 3600), "ok")        # 容器重建，次數歸零不算增加

    def test_docker_unavailable_keeps_state(self):
        state = {}
        build(T0, state, [container("a")])
        out = inv.build(T0 + 60, CFG, state, None, "docker ps 失敗", [], None, [])
        self.assertEqual(out["problems"][0]["status"], "bad")
        self.assertEqual(out["summary"]["bad"], 1)
        self.assertEqual(state["events"], [])           # 讀不到 Docker 不能被當成容器全部消失

    def test_no_secret_fields_and_image_digest(self):
        raw = container("a", image="repo/app:1@sha256:" + "a" * 64)
        raw["env"] = ["TOKEN=secret"]
        out = build(T0, {}, [raw])
        self.assertEqual(out["containers"][0]["image"], "repo/app:1")
        self.assertNotIn("secret", json.dumps(out))

    def test_ports(self):
        ports, public = inv.format_ports({"80/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8080"}, {"HostIp": "::", "HostPort": "8080"}],
                                          "5432/tcp": None})
        self.assertEqual(ports, ["0.0.0.0:8080->80/tcp"])
        self.assertTrue(public)

    def test_systemd(self):
        unit = {"name": "devspace.service", "load": "loaded", "active": "active", "sub": "running",
                "enabled": "enabled", "restart_count": 0, "started_at": T0}
        state = {}
        self.assertEqual(build(T0, state, [], units=[unit])["systemd"][0]["status"], "ok")
        out = build(T0 + 60, state, [], units=[dict(unit, active="failed", sub="failed")])
        self.assertEqual(out["systemd"][0]["status"], "bad")
        out = build(T0 + 120, state, [], units=[dict(unit, active="inactive", sub="dead")])
        self.assertEqual(out["systemd"][0]["status"], "bad")
        out = build(T0 + 180, state, [], units=[dict(unit, active="inactive", sub="dead", enabled="disabled")])
        self.assertEqual(out["systemd"][0]["status"], "ok")

    def test_config_missing_or_broken(self):
        self.assertEqual(inv.load_config("/nonexistent/services.json")["ignore"], [])
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "c.json")
            with open(p, "w") as f:
                f.write("{not json")
            self.assertEqual(inv.load_config(p)["names"], {})
            with open(p, "w") as f:
                json.dump({"extra_urls": [{"name": "x", "url": "http://insecure"}, {"name": "y", "url": "https://ok.example.com/h"}],
                           "systemd": ["a.service", 5]}, f)
            cfg = inv.load_config(p)
            self.assertEqual(cfg["extra_urls"], [{"name": "y", "url": "https://ok.example.com/h"}])
            self.assertEqual(cfg["systemd"], ["a.service"])
            self.assertEqual(cfg["ignore_images"], [])                     # 欄位缺少：行為不變
            for bad in ("twmc:*", {"a": 1}, 5, None):                       # 型別不對：當成沒有設定
                with open(p, "w") as f:
                    json.dump({"ignore_images": bad}, f)
                self.assertEqual(inv.load_config(p)["ignore_images"], [], bad)
            with open(p, "w") as f:
                json.dump({"ignore_images": ["twmc:*", 3, "", None]}, f)
            self.assertEqual(inv.load_config(p)["ignore_images"], ["twmc:*"])

    def test_ignore_images(self):
        """S4：映像符合 ignore_images 的容器完全不列入（比照 ignore），比對的是去掉 digest 的映像名稱。"""
        cfg = dict(CFG, ignore_images=["twmc:*"])
        state = {}
        rows = [container("a"), container("elastic_turing", image="twmc:latest@sha256:" + "b" * 64),
                container("other", image="twmc-ui:1")]
        for i in range(20):
            out = inv.build(T0 + 60 * i, cfg, state, rows, None, [], None, [])
        self.assertEqual([c["name"] for c in out["containers"]], ["a", "other"])
        self.assertNotIn("container:elastic_turing", state["items"])
        self.assertEqual(out["digest"]["added"], [])                  # 其他映像照常盤點（這裡是基準）
        out = inv.build(T0 + 60 * 20, cfg, state, rows + [container("late", image="twmc:2")], None, [], None, [])
        self.assertNotIn("container:late", state["items"])
        # 欄位缺少（舊設定）：照舊列入
        out = inv.build(T0, CFG, {}, rows, None, [], None, [])
        self.assertEqual(len(out["containers"]), 3)

    def test_repo_config_is_valid(self):
        cfg = inv.load_config(os.path.join(ROOT, "services.json"))
        self.assertIn("devspace.service", cfg["systemd"])
        # twmc-live-* 要被監控，隨機名稱（形容詞_人名）的排程容器不要
        self.assertEqual(cfg["ignore_images"], [])
        self.assertTrue(inv.ignored("peaceful_perlman", cfg["ignore"]))
        self.assertFalse(inv.ignored("twmc-live-night", cfg["ignore"]))
        self.assertFalse(inv.ignored("mvdis-watch-api-1", cfg["ignore"]))
        self.assertEqual(inv.describe(cfg, "ncu-backend")[0], "NCU 後端")

    def test_corrupt_state_becomes_baseline(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.json")
            with open(p, "w") as f:
                f.write("garbage")
            state = inv.load_state(p)
        out = build(T0, state, [container("a")])
        self.assertTrue(out["containers"][0]["baseline"])


def services_json(now, containers=(), domains=(), **kw):
    d = {"updated": now, "containers": list(containers), "systemd": [], "domains": list(domains), "problems": [],
         "extra_checks": [], "digest": {"added": [], "removed": []}}
    d.update(kw)
    return json.dumps(d).encode()


class WatchdogParseTest(unittest.TestCase):
    def test_parse_and_sanitize(self):
        raw = services_json(1000, containers=[{"name": "a\nb\x1b[31m", "title": "T" * 500, "status": "bad", "note": "n", "new": True},
                                              {"name": 5}, "junk"],
                            domains=[{"name": "ok.example.com"}, {"name": "bad host"}, {"name": "r.example.com", "redirect_only": True}],
                            extra_checks=[{"name": "x", "url": "http://no"}, {"name": "y", "url": "https://y.example.com/h"}])
        got, err = wd.parse_services(raw, 1100)
        self.assertIsNone(err)
        self.assertEqual(len(got["items"]), 1)
        self.assertNotIn("\n", got["items"][0]["name"])
        self.assertNotIn("\x1b", got["items"][0]["name"])
        self.assertLessEqual(len(got["items"][0]["show"]), 200)
        self.assertEqual([d["name"] for d in got["domains"]], ["ok.example.com", "r.example.com"])
        self.assertEqual(got["extra"], [{"name": "y", "url": "https://y.example.com/h"}])

    def test_stale_and_garbage(self):
        got, err = wd.parse_services(services_json(1000), 1000 + 301)
        self.assertIsNotNone(got)
        self.assertIn("沒有更新", err)
        for raw in (b"", b"not json", b"[]", b'{"updated":"x"}', b"x" * 2_000_000):
            got, err = wd.parse_services(raw, 1000)
            self.assertIsNone(got)
            self.assertTrue(err)

    def test_domain_checks(self):
        domains = [{"name": "chijiun.com"}, {"name": "dev.chijiun.com"}, {"name": "r.chijiun.com", "skip": True}]
        plan = wd.domain_checks(domains, [{"name": "x", "url": "https://x.example.com/h"}], {"https://chijiun.com/"})
        self.assertEqual([p["url"] for p in plan], ["https://dev.chijiun.com/", "https://x.example.com/h"])

    def test_public_https_rejects_unsafe(self):
        for url in ("http://example.com/", "https://10.0.0.37/", "https://169.254.169.254/", "https://user:pw@example.com/",
                    "https://example.com:8443/", "https://localhost/", "file:///etc/passwd"):
            self.assertIsNotNone(wd.public_https(url), url)


class WatchdogFlowTest(unittest.TestCase):
    """用假的拉取結果與假的 Telegram，跑完整的 main()，確認通知只發一次、恢復也會通知。"""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.sent = []
        self.clock = [2_000_000_000]
        self.raw = None
        self.fail_urls = set()
        wd.STATE_DIR = self.dir.name
        wd.STATE_FILE = os.path.join(self.dir.name, "state.json")
        wd.HEARTBEAT_HOUR = -1
        wd.fetch_services_raw = lambda: (self.raw, None) if self.raw is not None else (None, "SSH 連線失敗")
        wd.check = lambda url, codes, needle: (url not in self.fail_urls, "HTTP 200" if url not in self.fail_urls else "HTTP 502", 5)
        wd.check_alive = lambda url: wd.check(url, None, None)
        wd.send_telegram = lambda text: (self.sent.append(text), True)[1]
        wd.host_stats = lambda: {}
        wd.time.time = lambda: self.clock[0]
        if not hasattr(os, "uname"):
            os.uname = lambda: type("U", (), {"nodename": "test"})()
        # 假的 Telegram 設定（send_telegram 已被換成假的，不會真的送出）
        self.env = {k: os.environ.get(k) for k in TG_ENV}
        os.environ.update(TELEGRAM_BOT_TOKEN="test-token", TELEGRAM_CHAT_ID="1")

    def tearDown(self):
        for k, v in ORIGINAL.items():
            setattr(wd, k, v)
        wd.time.time = REAL_TIME
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.dir.cleanup()

    def read_state(self):
        with open(wd.STATE_FILE, encoding="utf-8") as f:
            return json.load(f)

    def tick(self, containers, domains=(), **kw):
        self.clock[0] += 60
        self.raw = None if containers is None else services_json(self.clock[0], containers, domains, **kw)
        wd.main()
        with open(os.path.join(self.dir.name, "status.json"), encoding="utf-8") as f:
            return json.load(f)

    def test_bad_alert_once_then_recover(self):
        ok = {"name": "a", "status": "ok", "note": "執行中"}
        bad = {"name": "a", "status": "bad", "note": "應該常駐卻沒有在跑"}
        self.tick([ok])
        self.tick([bad]); self.tick([bad])
        self.assertEqual(self.sent, [])
        st = self.tick([bad])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("服務異常", self.sent[0])
        self.assertEqual(st["services"]["alerting"], ["a"])
        for _ in range(5):
            self.tick([bad])
        self.assertEqual(len(self.sent), 1)             # 不重複洗版
        self.tick([ok])
        self.assertEqual(len(self.sent), 2)
        self.assertIn("已恢復", self.sent[1])
        self.tick([ok])
        self.assertEqual(len(self.sent), 2)

    def test_new_service_notified_once(self):
        new = {"name": "zz", "status": "ok", "note": "執行中", "new": True, "image": "busybox"}
        self.tick([{"name": "a", "status": "ok"}])
        self.tick([{"name": "a", "status": "ok"}, new])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("發現新服務", self.sent[0])
        self.assertIn("已自動納入監控，如需補充網址請告訴我", self.sent[0])
        for _ in range(3):
            self.tick([{"name": "a", "status": "ok"}, new])
        self.tick([{"name": "a", "status": "ok"}])       # 消失
        self.tick([{"name": "a", "status": "ok"}, new])  # 又出現，仍不重複通知
        self.assertEqual(len(self.sent), 1)

    def test_new_not_marked_when_telegram_fails(self):
        new = {"name": "zz", "status": "ok", "new": True}
        wd.send_telegram = lambda text: False
        self.tick([new]); self.tick([new])
        wd.send_telegram = lambda text: (self.sent.append(text), True)[1]
        self.tick([new])
        self.assertEqual(len(self.sent), 1)

    def test_pull_failure_and_stale(self):
        self.tick([{"name": "a", "status": "ok"}], domains=[{"name": "dev.example.com"}])
        self.tick(None); self.tick(None)
        self.assertEqual(self.sent, [])
        st = self.tick(None)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("A1 沒有回報服務清單", self.sent[0])
        self.assertFalse(st["services"]["ok"])
        # 拉不到清單時，網域照樣用上次的清單檢查
        self.assertIn("網域 dev.example.com", [c["name"] for c in st["checks"]])
        self.tick(None)
        self.assertEqual(len(self.sent), 1)
        self.tick([{"name": "a", "status": "ok"}], domains=[{"name": "dev.example.com"}])
        self.assertEqual(len(self.sent), 2)
        self.assertIn("已恢復回報", self.sent[1])
        # 過期的清單也算沒有回報
        for _ in range(3):
            self.clock[0] += 60
            self.raw = services_json(self.clock[0] - 400, [{"name": "a", "status": "bad"}])
            wd.main()
        self.assertEqual(len(self.sent), 3)
        self.assertIn("沒有更新", self.sent[2])

    def test_domain_check_alert_and_status_compat(self):
        doms = [{"name": "chijiun.com"}, {"name": "dev.example.com"}, {"name": "r.example.com", "redirect_only": True}]
        st = self.tick([], domains=doms)
        names = [c["name"] for c in st["checks"]]
        self.assertEqual(names[:5], [c[0] for c in wd.CHECKS])     # 既有 5 項順序與名稱不變
        self.assertEqual(names[5:], ["網域 dev.example.com"])
        for c in st["checks"]:
            for field in ("name", "ok", "detail", "ms", "fails", "alerted"):
                self.assertIn(field, c)
        self.assertEqual(st["checks"][0]["domain"], "chijiun.com")
        self.fail_urls.add("https://dev.example.com/")
        for _ in range(3):
            st = self.tick([], domains=doms)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("網域 dev.example.com 異常", self.sent[0])
        self.tick([], domains=doms[:1])                             # 網域從清單移除
        self.assertIn("停止檢查", self.sent[1])

    def assert_static_ran(self, st):
        self.assertEqual([c["name"] for c in st["checks"]][:5], [c[0] for c in wd.CHECKS])
        self.assertTrue(os.path.exists(wd.STATE_FILE))

    def test_bad_inventory_does_not_stop_watchdog(self):
        """B1：清單格式錯誤（型別不對、巢狀太深）時，寫死的檢查照跑、state 與 status 照存，並當成拉不到清單。"""
        deep = b'{"updated":%d,"containers":' + b"[" * 200_000 + b"]" * 200_000 + b"}"
        bads = [lambda t: json.dumps({"updated": t, "containers": 5}).encode(),
                lambda t: json.dumps({"updated": t, "digest": {"added": 5}}).encode(),
                lambda t: json.dumps({"updated": t, "problems": True}).encode(),
                lambda t: json.dumps({"updated": t, "extra_checks": "x", "domains": {"a": 1}, "systemd": 3}).encode(),
                lambda t: deep % t,
                lambda t: b'{"updated": true}']
        for make in bads:
            self.clock[0] += 60
            self.raw = make(self.clock[0])
            wd.main()
            with open(os.path.join(self.dir.name, "status.json"), encoding="utf-8") as f:
                st = json.load(f)
            self.assert_static_ran(st)
        # 5、6 是格式錯誤（拉不到），1～4 只是欄位型別不對，被當成空的，清單本身仍算有回報
        self.assertFalse(st["services"]["ok"])

    def test_unexpected_errors_still_save(self):
        """B1：拉取、解析、處理清單時發生任何意外，寫死的檢查與存檔都不受影響。"""
        def boom(*a, **k):
            raise RuntimeError("x")
        wd.fetch_services_raw = boom
        st = self.tick([])
        self.assert_static_ran(st)
        self.assertFalse(st["services"]["ok"])
        self.assertIn("RuntimeError", st["services"]["error"])
        wd.fetch_services_raw = ORIGINAL["fetch_services_raw"]
        wd.fetch_services_raw = lambda: (self.raw, None)
        orig = wd.parse_services
        try:
            wd.parse_services = lambda raw, now: ({"updated": now, "items": [{"key": 1}], "domains": [], "extra": [],
                                                    "added": [], "removed": []}, None)
            for _ in range(3):
                st = self.tick([])
            self.assert_static_ran(st)
            self.assertFalse(st["services"]["ok"])                 # 處理失敗也算沒有回報
            self.assertIn("A1 沒有回報服務清單", self.sent[-1])
        finally:
            wd.parse_services = orig

    def test_parse_services_never_raises(self):
        for raw in (b'{"updated":1,"containers":5}', b'{"updated":1,"digest":{"added":5}}', b'{"updated":1,"problems":true}',
                    b'{"updated":1,"containers":[' + b"[" * 300_000 + b"]" * 300_000 + b"]}",
                    b'{"updated":1,"containers":[{"name":"a","status":["x"],"new":{"a":1}}]}', b"\xff\xfe"):
            got, err = wd.parse_services(raw, 1)
            self.assertTrue(got is None or isinstance(got["items"], list), raw[:40])

    def test_new_service_hourly_limit_and_cap(self):
        """N4：新服務通知每小時有上限；已通知紀錄有數量上限。"""
        for i in range(wd.NEW_NOTIFY_PER_HOUR + 2):
            self.tick([{"name": f"n{i}", "status": "ok", "new": True}])
        self.assertEqual(len(self.sent), wd.NEW_NOTIFY_PER_HOUR)
        self.clock[0] += 3600
        self.tick([{"name": "later", "status": "ok", "new": True}])
        self.assertEqual(len(self.sent), wd.NEW_NOTIFY_PER_HOUR + 1)
        state = self.read_state()
        state["svc_new"] = {f"container:x{i}": self.clock[0] - i for i in range(wd.NOTIFIED_MAX + 50)}
        with open(wd.STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f)
        self.tick([])
        state = self.read_state()
        self.assertEqual(len(state["svc_new"]), wd.NOTIFIED_MAX)
        self.assertIn("container:x0", state["svc_new"])            # 留下最新的
        self.assertNotIn(f"container:x{wd.NOTIFIED_MAX + 49}", state["svc_new"])

    def test_end_to_end_short_lived_containers_not_notified(self):
        """B3 端到端：盤點程式的輸出直接餵給看門狗。twmc 這類幾分鐘的短命容器不發通知，
        存在超過門檻的新容器只發一次。"""
        istate = {}

        def run(names):
            self.clock[0] += 60
            out = inv.build(self.clock[0], CFG, istate, [container(n) for n in names], None, [], None, [])
            self.raw = json.dumps(out).encode()
            wd.main()

        run(["a"])
        for span in (0, 61, 183, 303):
            for _ in range(span // 60 + 1):
                run(["a", "elastic_turing"])
            for _ in range(4):
                run(["a"])
        self.assertEqual([s for s in self.sent if "發現新服務" in s], [])
        for _ in range(25):
            run(["a", "zz-inventory-test"])
        news = [s for s in self.sent if "發現新服務" in s]
        self.assertEqual(len(news), 1)
        self.assertIn("zz-inventory-test", news[0])

    def test_end_to_end_ignore_images(self):
        """S4：映像符合 ignore_images 的容器（twmc 排程的隨機名稱容器）就算存在超過 15 分鐘，也不列入、不通知。"""
        istate = {}
        cfg = dict(CFG, ignore_images=["twmc:*"])

        def run(rows):
            self.clock[0] += 60
            out = inv.build(self.clock[0], cfg, istate, rows, None, [], None, [])
            self.raw = json.dumps(out).encode()
            wd.main()
            return out

        run([container("a")])
        for _ in range(30):
            out = run([container("a"), container("stuck_random", image="twmc:latest", restart="no")])
            self.assertEqual([c["name"] for c in out["containers"]], ["a"])
        for _ in range(5):
            out = run([container("a")])
        self.assertEqual(self.sent, [])
        self.assertEqual(out["digest"], {"window_hours": 24, "added": [], "removed": []})
        self.assertEqual(sorted(istate["items"]), ["container:a"])

    def test_daily_report(self):
        wd.HEARTBEAT_HOUR = 0
        self.tick([{"name": "a", "status": "ok"}, {"name": "b", "status": "warn"}],
                  digest={"added": [{"kind_label": "容器", "name": "b"}], "removed": []})
        self.assertEqual(len(self.sent), 1)
        self.assertIn("每日回報：全部正常", self.sent[0])
        self.assertIn("共 2 個，異常 0 個、需注意 1 個", self.sent[0])
        self.assertIn("新增：容器 b；消失：無", self.sent[0])
        self.tick([{"name": "a", "status": "ok"}])
        self.assertEqual(len(self.sent), 1)


class SlowServer:
    """本機的假 HTTP 伺服器：/stream 每 0.3 秒送一小段（像 SSE），永遠不結束；/hang 送完標頭就不動；/ok 正常回應。"""

    def __init__(self):
        import http.server
        import threading

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path == "/ok":
                    body = "內容 needle".encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                try:
                    for _ in range(200):
                        if self.path == "/stream":
                            self.wfile.write(b"data: ping\n\n")
                            self.wfile.flush()
                        time.sleep(0.3)
                except OSError:
                    pass

        import time
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class FakeTelegram:
    """本機的假 Telegram API：mode="ok" 立刻回 200 並記下訊息；mode="hang" 收下請求後一直不回。"""

    def __init__(self):
        import http.server
        import threading
        import time
        import urllib.parse
        owner = self
        self.mode, self.texts = "ok", []

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if owner.mode == "hang":
                    time.sleep(30)
                    return
                owner.texts.append(urllib.parse.parse_qs(body.decode())["text"][0])
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class SimulatedKill(BaseException):
    """模擬 systemd 在中途砍掉程式（不是一般 Exception，main() 不會接住）。"""


class WatchdogTelegramBudgetTest(unittest.TestCase):
    """S2：Telegram 網路很慢或卡住時，單次執行仍在預算內結束、state 與 status.json 都有寫；
    送成功的通知立刻存檔，下一輪不重送。"""

    @classmethod
    def setUpClass(cls):
        cls.tg = FakeTelegram()

    @classmethod
    def tearDownClass(cls):
        cls.tg.close()

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.tg.mode, self.tg.texts = "ok", []
        self.env = {k: os.environ.get(k) for k in TG_ENV}
        os.environ.update(TELEGRAM_BOT_TOKEN="test-token", TELEGRAM_CHAT_ID="1")
        self.orig_threshold = wd.FAIL_THRESHOLD
        wd.FAIL_THRESHOLD = 1                       # 一次失敗就警報，方便一次執行就送好幾則
        wd.STATE_DIR = self.dir.name
        wd.STATE_FILE = os.path.join(self.dir.name, "state.json")
        wd.HEARTBEAT_HOUR = 0                       # 也會送每日回報
        wd.TG_API = self.tg.url
        wd.fetch_services_raw = lambda: (None, "SSH 連線失敗")   # A1 拉不到 → 也會送「沒有回報清單」
        wd.check = lambda url, codes, needle: (False, "HTTP 502", 5)
        wd.check_alive = lambda url: wd.check(url, None, None)
        wd.host_stats = lambda: {}
        if not hasattr(os, "uname"):
            os.uname = lambda: type("U", (), {"nodename": "test"})()

    def tearDown(self):
        for k, v in ORIGINAL.items():
            setattr(wd, k, v)
        wd.FAIL_THRESHOLD = self.orig_threshold
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.dir.cleanup()

    def run_main(self):
        import time
        t = time.monotonic()
        wd.main()
        return time.monotonic() - t

    def read(self, name):
        with open(os.path.join(self.dir.name, name), encoding="utf-8") as f:
            return json.load(f)

    def small_budget(self):
        wd.RUN_BUDGET, wd.TG_SEND_MAX, wd.TG_MIN_LEFT, wd.SAVE_RESERVE = 8, 2, 1, 0.5

    def test_hanging_telegram_finishes_within_budget(self):
        self.small_budget()
        self.tg.mode = "hang"
        took = self.run_main()
        self.assertLess(took, wd.RUN_BUDGET)
        self.assertLess(took, wd.TG_SEND_MAX + 2)     # 第一則卡住後，後面的不再嘗試
        state, status = self.read("state.json"), self.read("status.json")
        self.assertEqual(len(status["checks"]), len(wd.CHECKS))
        self.assertFalse(any(c["alerted"] for c in state["checks"].values()))   # 沒送成功就不標記
        self.assertNotIn("heartbeat", state)
        # 網路恢復後下一分鐘補送，而且每則只送一次
        self.tg.mode = "ok"
        self.run_main()
        self.run_main()
        kinds = [t.splitlines()[0] for t in self.tg.texts]
        self.assertEqual(sorted(kinds), sorted(["【看門狗】網站異常", "【看門狗】A1 沒有回報服務清單",
                                                kinds[-1]]))
        self.assertTrue(kinds[-1].startswith("【看門狗】每日回報"))

    def test_dns_like_hang_has_hard_cap(self):
        """_post_telegram 本身卡住（例如 DNS 查詢不受 socket timeout 限制）也會在 TG_SEND_MAX 秒放棄。"""
        import threading
        self.small_budget()
        never = threading.Event()
        wd._post_telegram = lambda url, data, timeout: never.wait(60)
        took = self.run_main()
        never.set()
        self.assertLess(took, wd.TG_SEND_MAX + 2)
        self.assertTrue(os.path.exists(os.path.join(self.dir.name, "status.json")))

    def test_skip_when_budget_low(self):
        wd.RUN_BUDGET, wd.TG_MIN_LEFT = 1, 5        # 一開始就不夠 → 全部不送、不標記
        self.run_main()
        self.assertEqual(self.tg.texts, [])
        self.assertFalse(any(c["alerted"] for c in self.read("state.json")["checks"].values()))
        wd.RUN_BUDGET, wd.TG_MIN_LEFT = ORIGINAL["RUN_BUDGET"], ORIGINAL["TG_MIN_LEFT"]
        self.run_main()
        self.assertEqual(len(self.tg.texts), 3)

    def test_sent_flags_persisted_before_kill(self):
        """送成功後、存最後的檔之前被砍掉：已送的旗標已經存檔，下一輪不重送。"""
        def killed(*a, **k):
            raise SimulatedKill()
        wd.daily_report = killed
        with self.assertRaises(SimulatedKill):
            wd.main()
        state = self.read("state.json")
        self.assertTrue(all(c["alerted"] for c in state["checks"].values()))
        self.assertTrue(state["svc_pull"]["alerted"])
        self.assertEqual(len(self.tg.texts), 2)
        wd.daily_report = ORIGINAL["daily_report"]
        wd.HEARTBEAT_HOUR = -1
        for _ in range(3):
            self.run_main()
        self.assertEqual(len(self.tg.texts), 2)       # 沒有重送


class WatchdogTimeoutTest(unittest.TestCase):
    """B2／N7／N3：外部檢查與拉取都有整體期限，不會讓看門狗卡住。"""

    @classmethod
    def setUpClass(cls):
        cls.server = SlowServer()

    @classmethod
    def tearDownClass(cls):
        cls.server.close()

    def setUp(self):
        wd.TIMEOUT = 2

    def tearDown(self):
        for k, v in ORIGINAL.items():
            setattr(wd, k, v)

    def timed(self, fn, *a):
        import time
        t = time.monotonic()
        r = fn(*a)
        return r, time.monotonic() - t

    def test_stream_with_needle_fails_within_deadline(self):
        (ok, detail, ms), took = self.timed(ORIGINAL["check"], self.server.url + "/stream", {200}, "找不到的字")
        self.assertFalse(ok)
        self.assertIn("逾時", detail)
        self.assertLess(took, wd.TIMEOUT + 3)   # 期限 2 秒＋本機連線的誤差；修正前會無限期卡住

    def test_hang_after_headers_with_needle(self):
        (ok, detail, ms), took = self.timed(ORIGINAL["check"], self.server.url + "/hang", {200}, "找不到的字")
        self.assertFalse(ok)
        self.assertLess(took, wd.TIMEOUT + 3)   # 期限 2 秒＋本機連線的誤差；修正前會無限期卡住

    def test_alive_checks_do_not_read_body(self):
        (ok, detail, ms), took = self.timed(ORIGINAL["check"], self.server.url + "/stream", None, None)
        self.assertTrue(ok, detail)
        self.assertLess(took, wd.TIMEOUT + 1)        # 讀 body 的話會一直等到期限並判為逾時（失敗）
        (ok, detail, ms), took = self.timed(ORIGINAL["check"], self.server.url + "/hang", {200}, None)
        self.assertTrue(ok, detail)
        self.assertLess(took, wd.TIMEOUT + 1)

    def test_needle_found(self):
        ok, detail, ms = ORIGINAL["check"](self.server.url + "/ok", {200}, "needle")
        self.assertTrue(ok, detail)
        ok, detail, ms = ORIGINAL["check"](self.server.url + "/ok", {200}, "沒有這個")
        self.assertFalse(ok)

    def test_run_checks_overall_deadline(self):
        import threading
        import time
        never = threading.Event()
        wd.check = lambda url, codes, needle: (never.wait(30), "x", 1) if "slow" in url else (True, "HTTP 200", 1)
        wd.check_alive = lambda url: wd.check(url, None, None)
        plan = [{"name": n, "url": u, "kind": k, "domain": None, "codes": None, "needle": None}
                for n, u, k in (("a", "https://a/", "static"), ("slow", "https://slow/", "domain"), ("b", "https://b/", "domain"))]
        t = time.monotonic()
        out = wd.run_checks(plan, deadline=t + 4)   # 期限放寬：正常的 a、b 在機器很忙時也來得及
        self.assertLess(time.monotonic() - t, 8)     # 卡住的那個不會拖住（它自己要等 30 秒）
        self.assertEqual([o[0] for o in out], [True, False, True])
        self.assertIn("逾時", out[1][1])
        never.set()

    def test_fetch_caps_size(self):
        """N3：A1 回傳超過上限就砍掉，不全部讀進記憶體。"""
        with tempfile.TemporaryDirectory() as d:
            for name in ("k", "h"):
                open(os.path.join(d, name), "w").close()
            wd.SVC_KEY, wd.SVC_KNOWN_HOSTS = os.path.join(d, "k"), os.path.join(d, "h")
            real = wd.subprocess.Popen
            big = "import sys\nsys.stdout.write('x' * 3_000_000)\n"
            small = "import sys\nsys.stdout.write('{\"updated\": 1}')\n"
            try:
                for code, want in ((big, (None, "內容太大")), (small, (b'{"updated": 1}', None))):
                    wd.subprocess.Popen = lambda cmd, **kw: real([sys.executable, "-I", "-c", code], **kw)
                    self.assertEqual(wd.fetch_services_raw(), want)
            finally:
                wd.subprocess.Popen = real


if __name__ == "__main__":
    sys.exit(unittest.main(verbosity=1))
