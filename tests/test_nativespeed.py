"""The dashboard's own speed tests, run with a stand-in for the command line
tools: what is read from them, one at a time, the timeout, the schedule, who
may start one, and the alerts."""

import asyncio
import json
import sys
import time

import pytest
from fastapi.testclient import TestClient

import main
import nativespeed
from apiclient import ApiError

PASSWORD = "first-password"
HOUR = 3600.0
EXTERNAL = "81.2.69.142"

LIBRESPEED = [{"timestamp": "2026-12-28T10:00:00Z", "server": {"name": "Frankfurt", "url": "https://x"},
               "client": {"ip": EXTERNAL, "org": "AS1 Fibre Co"}, "bytes_sent": 100, "bytes_received": 900,
               "ping": 12.5, "jitter": 1.5, "upload": 40.0, "download": 300.0, "share": ""}]
OOKLA = {"type": "result", "timestamp": "2026-12-28T10:00:00Z", "ping": {"jitter": 0.4, "latency": 8.1},
         "download": {"bandwidth": 37_500_000, "bytes": 900}, "upload": {"bandwidth": 5_000_000, "bytes": 100},
         "packetLoss": 1.25, "isp": "Fibre Co", "interface": {"externalIp": EXTERNAL},
         "server": {"name": "Host", "location": "Lahore"}, "result": {"url": "https://x"}}

STAND_IN = """
import json, sys, time
plan = json.load(open(sys.argv[1], encoding="utf-8"))
if "--version" in sys.argv:
    print(plan["version"])
    sys.exit(0)
open(sys.argv[1] + ".runs", "a").write(" ".join(sys.argv[2:]) + "\\n")
time.sleep(plan.get("sleep", 0))
sys.stdout.write(plan.get("out", ""))
sys.stderr.write(plan.get("err", ""))
sys.exit(plan.get("code", 0))
"""


class Tool:
    """What the stand-in answers with, and how it was run."""

    def __init__(self, folder):
        self.script, self.plan = folder / "tool.py", folder / "plan.json"
        self.script.write_text(STAND_IN, encoding="utf-8")
        self.installed = True
        self.says(json.dumps(LIBRESPEED))

    def says(self, out="", version="librespeed-cli 1.0.15", **rest):
        self.plan.write_text(json.dumps({"out": out, "version": version, **rest}), encoding="utf-8")

    def locate(self, name):
        return [sys.executable, str(self.script), str(self.plan)] if self.installed else None

    @property
    def runs(self):
        log = self.plan.with_name("plan.json.runs")
        return log.read_text().splitlines() if log.exists() else []


@pytest.fixture
def tool(tmp_path, monkeypatch):
    stand_in = Tool(tmp_path)
    monkeypatch.setattr(nativespeed, "_locate", stand_in.locate)
    return stand_in


@pytest.fixture
def c(tmp_path, monkeypatch, tool):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "history.db"))
    monkeypatch.setattr(main, "native_speed", nativespeed.Runner())

    async def deliver(title, message, tone):
        pass
    monkeypatch.setattr(main, "deliver", deliver)
    main.init_db()
    engine = main.alert_engine
    for kept in (engine.active, engine.pending, engine.quiet_keys, engine.calm_since):
        kept.clear()
    with_loop = TestClient(main.app)
    token = with_loop.post("/api/auth/register", json={"username": "admin", "password": PASSWORD}).json()["token"]
    with_loop.headers["Authorization"] = f"Bearer {token}"
    return with_loop


def viewer(c):
    c.post("/api/users", json={"username": "hermes", "password": "viewer-pass-1", "role": "viewer",
                               "current_password": PASSWORD})
    token = c.post("/api/auth/login", json={"username": "hermes", "password": "viewer-pass-1"}).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def put(c, **body):
    r = c.put("/api/settings/nativespeed", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def settings(**change):
    return {**nativespeed.DEFAULT_SETTINGS, "enabled": True, **change}


async def finish():
    """Let the test started in the background end."""
    while main._background:
        await asyncio.gather(*list(main._background))


def start(started_by="manual"):
    async def go():
        started = main.start_native_speed(nativespeed.read_settings(main.DB_PATH), started_by)
        await finish()
        return started
    return asyncio.run(go())


def poll():
    async def go():
        await main.poll_native_speed()
        await finish()
    asyncio.run(go())


def row(down, hours_ago, ok=True, tool="librespeed"):
    return {"at": time.time() - hours_ago * HOUR, "tool": tool, "started_by": "schedule", "ok": ok,
            "down": down * 1e6 if ok else None, "up": 40e6 if ok else None, "error": "" if ok else "no route"}


# --- Reading the tools ------------------------------------------------------------------

def test_librespeed_is_read_in_bits_per_second():
    r = nativespeed.parse_librespeed(json.dumps(LIBRESPEED))
    assert (r["down"], r["up"], r["ping"], r["jitter"], r["loss"]) == (300e6, 40e6, 12.5, 1.5, None)
    assert (r["bytes"], r["server"], r["isp"]) == (1000, "Frankfurt", "AS1 Fibre Co")
    assert EXTERNAL not in json.dumps(r)
    assert nativespeed.parse_librespeed(json.dumps(LIBRESPEED[0]))["down"] == 300e6      # older: not in a list


def test_ookla_is_read_past_its_other_lines():
    out = '{"type":"log","level":"info","message":"hello"}\nnot json\n' + json.dumps(OOKLA)
    r = nativespeed.parse_ookla(out)
    assert (r["down"], r["up"], r["ping"], r["jitter"], r["loss"]) == (300e6, 40e6, 8.1, 0.4, 1.25)
    assert (r["bytes"], r["server"], r["isp"]) == (1000, "Host, Lahore", "Fibre Co")
    assert EXTERNAL not in json.dumps(r)


@pytest.mark.parametrize("parse, out", [
    (nativespeed.parse_librespeed, "[]"), (nativespeed.parse_librespeed, "null"),
    (nativespeed.parse_librespeed, "oops"), (nativespeed.parse_librespeed, '[{"download": 0, "upload": 0}]'),
    (nativespeed.parse_ookla, ""), (nativespeed.parse_ookla, '{"type": "result"}'),
])
def test_an_answer_without_a_speed_is_a_failure(parse, out):
    with pytest.raises(ApiError):
        parse(out)


def test_a_missing_tool_and_the_other_speedtest_are_told_apart(tool):
    tool.says(version="speedtest-cli 2.1.3")
    with pytest.raises(ApiError, match="not Ookla's"):
        nativespeed.find("ookla")
    tool.says(version="Speedtest by Ookla 1.2.0.84")
    assert nativespeed.find("ookla")["version"] == "Speedtest by Ookla 1.2.0.84"
    tool.installed = False
    with pytest.raises(ApiError, match="librespeed-cli is not installed"):
        nativespeed.find("librespeed")


def test_a_failure_says_why(tool):
    tool.says(err='{"type":"log","level":"error","message":"No servers defined"}\n', code=2)
    r = nativespeed.Runner().test(settings(), "manual", 1.0)
    assert (r["ok"], r["error"]) == (False, "No servers defined")
    tool.says(err="first\nCould not resolve host\n", code=1)
    assert nativespeed.Runner().test(settings(), "manual", 1.0)["error"] == "Could not resolve host"


def test_a_test_that_hangs_is_stopped(tool, monkeypatch):
    monkeypatch.setattr(nativespeed, "TIMEOUT", 1)
    tool.says(json.dumps(LIBRESPEED), sleep=30)
    began = time.time()
    r = nativespeed.Runner().test(settings(), "manual", 1.0)
    assert not r["ok"] and "had not finished" in r["error"] and time.time() - began < 15


def test_ookla_never_runs_before_its_licence_is_accepted(tool):
    tool.says(json.dumps(OOKLA), version="Speedtest by Ookla 1.2.0.84")
    r = nativespeed.Runner().test(settings(tool="ookla"), "manual", 1.0)
    assert not r["ok"] and "licence" in r["error"] and tool.runs == []
    assert nativespeed.Runner().test(settings(tool="ookla", accept_ookla=True), "manual", 1.0)["ok"]
    assert "--accept-license" in tool.runs[0]


# --- The schedule ---------------------------------------------------------------------------

def test_when_the_next_test_is_due():
    now = 1_000_000.0
    assert nativespeed.next_run(settings(), now - HOUR, now) is None                     # no schedule by default
    six = settings(every_hours=6)
    assert nativespeed.next_run(six, None, now) == now
    assert nativespeed.next_run(six, now - HOUR, now) == now + 5 * HOUR
    assert nativespeed.next_run(six, now - 9 * HOUR, now) == now
    assert nativespeed.next_run(six, now + 9 * HOUR, now) == now                         # the clock was set back
    assert nativespeed.next_run({**six, "enabled": False}, None, now) is None


def test_the_schedule_runs_a_test_when_due_and_only_then(c, tool):
    poll()
    put(c, enabled=True)
    poll()
    assert tool.runs == []                  # off, and then on without a schedule
    put(c, every_hours=6)
    poll()
    poll()
    assert len(tool.runs) == 1
    [r] = c.get("/api/nativespeed").json()["results"]
    assert r["started_by"] == "schedule" and r["down"] == 300e6


# --- Running one from the dashboard ------------------------------------------------------------

def test_reading_never_starts_a_test_and_running_one_adds_it(c, tool):
    assert c.post("/api/nativespeed/run").status_code == 400           # off
    put(c, enabled=True)
    assert "nativespeed" in c.get("/api/auth/me?navigation=true").json()["pages"]["network"]
    view = c.get("/api/nativespeed").json()
    assert view["results"] == [] and view["next"] is None and view["running"] is None and tool.runs == []
    assert start()
    view = c.get("/api/nativespeed").json()
    assert view["results"][0]["started_by"] == "manual" and view["bytes"] == 1000 and view["running"] is None
    assert view["tool"] == "LibreSpeed" and EXTERNAL not in json.dumps(view)


def test_the_run_button(c, monkeypatch):
    put(c, enabled=True)
    asked = []
    monkeypatch.setattr(main, "start_native_speed", lambda s, by: asked.append(by) or True)
    assert c.post("/api/nativespeed/run").status_code == 202 and asked == ["manual"]


def test_one_test_at_a_time(c, tool):
    put(c, enabled=True)
    tool.says(json.dumps(LIBRESPEED), sleep=0.3)

    async def both():
        s = nativespeed.read_settings(main.DB_PATH)
        answers = [main.start_native_speed(s, "manual"), main.start_native_speed(s, "schedule")]
        await finish()
        return answers
    assert asyncio.run(both()) == [True, False] and len(tool.runs) == 1
    main.native_speed.claim(time.time())
    assert c.post("/api/nativespeed/run").status_code == 409
    main.native_speed.release()


def test_a_failed_run_is_kept_and_the_next_one_works(c, tool):
    put(c, enabled=True)
    tool.installed = False
    start()
    tool.installed = True
    start()
    first, second = c.get("/api/nativespeed").json()["results"]
    assert not first["ok"] and "not installed" in first["error"] and first["down"] is None
    assert second["ok"] and main.native_speed.started is None


def test_checking_the_tool_runs_no_test(c, tool):
    assert c.post("/api/nativespeed/test", json={}).json() == {"ok": True, "version": "librespeed-cli 1.0.15"}
    assert tool.runs == []
    tool.installed = False
    r = c.post("/api/nativespeed/test", json={"tool": "ookla"})
    assert r.status_code == 502 and "speedtest is not installed" in r.json()["detail"]


def test_viewers_see_results_but_start_and_change_nothing(c):
    put(c, enabled=True)
    v = viewer(c)
    assert c.get("/api/nativespeed", headers=v).status_code == 200
    assert c.post("/api/nativespeed/run", headers=v).status_code == 403
    assert c.post("/api/nativespeed/test", json={}, headers=v).status_code == 403
    assert c.get("/api/settings/nativespeed", headers=v).status_code == 403
    assert c.put("/api/settings/nativespeed", json={"every_hours": 1}, headers=v).status_code == 403


@pytest.mark.parametrize("bad", [{"every_hours": 2}, {"every_hours": True}, {"tool": "wget"}, {"tool": []},
                                 {"enabled": "yes"}, {"accept_ookla": 1}, {"enabled": True, "tool": "ookla"}])
def test_settings_are_checked(c, bad):
    assert c.put("/api/settings/nativespeed", json=bad).status_code == 400
    assert c.get("/api/settings/nativespeed").json() == nativespeed.DEFAULT_SETTINGS


# --- History and alerts ------------------------------------------------------------------------

def test_each_tool_has_its_own_history_for_30_days(c):
    for r in (row(300, 31 * 24), row(300, 3), row(900, 2, tool="ookla"), row(310, 1)):
        nativespeed.record(main.DB_PATH, r)
    put(c, enabled=True)
    assert [r["down"] for r in c.get("/api/nativespeed").json()["results"]] == [300e6, 310e6]
    put(c, tool="ookla", accept_ookla=True)
    view = c.get("/api/nativespeed").json()
    assert [r["down"] for r in view["results"]] == [900e6] and view["problem"] is None


def test_a_slow_or_failed_test_alerts_until_one_is_fine(c):
    put(c, enabled=True)
    for hours in (5, 4, 3):
        nativespeed.record(main.DB_PATH, row(300, hours))

    def after(r):
        nativespeed.record(main.DB_PATH, r)
        poll()
        return main.alert_engine.active.get("nativespeed:latest")
    alert = after(row(90, 2))
    assert alert["title"] == "Internet slow: 90 Mbps down" and "The latest test measured" in alert["message"]
    assert after(row(310, 1)) is None
    assert "no route" in after(row(0, 0.5, ok=False))["message"]
    main.alert_engine.check_nodes(time.time(), {}, {})
    assert "nativespeed:latest" in main.alert_engine.active        # the node check leaves it be
    put(c, enabled=False)
    assert "nativespeed:latest" not in main.alert_engine.active


def test_nothing_of_speedtest_tracker_is_left_after_the_update(c):
    from apiclient import load_settings, save_settings
    save_settings(main.DB_PATH, "speedtest", {"enabled": True, "url": "http://192.0.2.1", "token": "old-token"})
    put(c, enabled=True)
    main.init_db()
    assert load_settings(main.DB_PATH, "speedtest", {}) == {}
    assert c.get("/api/settings/nativespeed").json()["enabled"] is True
    main.alert_engine.active["speedtest:latest"] = {"key": "speedtest:latest", "title": "t", "started": 1.0}
    main.alert_engine.check_nodes(time.time(), {}, {})
    assert "speedtest:latest" not in main.alert_engine.active
