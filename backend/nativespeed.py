"""Speed tests the dashboard runs itself, from the machine it runs on: on
demand, or on a schedule an admin turns on.

A test is one run of a command line tool installed on that machine:
  librespeed  librespeed-cli --json: a list of {timestamp, server {name, url},
              client {ip, org}, bytes_sent, bytes_received, ping and jitter
              (ms), upload and download (Mbps, whatever its help says)}. An
              empty list when no server answered. LGPL-3.0.
  ookla       Ookla's speedtest --format=json: one line {"type": "result", ping
              {latency, jitter}, download and upload {bandwidth (bytes per
              second), bytes}, packetLoss, isp, server {name, location}}, or
              {"type": "log", "level": "error", "message"} lines. Its licence
              (personal, non-commercial use) must be accepted, so it runs only
              once an admin has said they do. The older, unrelated speedtest-cli
              also installs a command called "speedtest"; that one is not used.

A test uses the whole connection for about half a minute, so nothing starts
one but the Run button and the schedule: reading results never does. One runs
at a time, and one that hangs is stopped after TIMEOUT.

Kept for 30 days: speeds, ping, jitter, packet loss, the server and the ISP,
or why it failed. Never the external address the tools report. Each tool's
results are read on their own, as they do not measure alike: switching tools
starts a new "usual".

Told: the latest test failed, or came in under `slow_pct` of the 30 days'
median download (an alert until a test is back over it).
"""

import json
import os
import shutil
import sqlite3
import statistics
import subprocess
import tempfile
import threading
from contextlib import closing
from typing import List, Optional

from apiclient import ApiError, load_settings, save_settings

POLL_EVERY = 60            # how often the schedule is looked at
TIMEOUT = 120              # seconds a test may take
DAYS = 30
SETTINGS_KEY = "nativespeed"
DEFAULT_SETTINGS = {"enabled": False, "tool": "librespeed", "accept_ookla": False, "every_hours": 0,
                    "slow_pct": 50, "alerts": "notify"}
EVERY_CHOICES = (0, 1, 3, 6, 12, 24)      # hours; 0: only when asked
SLOW_CHOICES = (25, 40, 50, 60, 75)
TOOLS = {
    "librespeed": {"name": "LibreSpeed", "command": "librespeed-cli", "args": ["--json"]},
    "ookla": {"name": "Ookla Speedtest", "command": "speedtest",
              "args": ["--format=json", "--accept-license", "--accept-gdpr"]},
}


def create_tables(cursor):
    cursor.execute("""CREATE TABLE IF NOT EXISTS native_speed (
        id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, tool TEXT NOT NULL, started_by TEXT NOT NULL,
        ok INTEGER NOT NULL, down REAL, up REAL, ping REAL, jitter REAL, loss REAL, bytes REAL,
        server TEXT NOT NULL DEFAULT '', isp TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '')""")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_native_speed_at ON native_speed(at)")


# --- Settings ----------------------------------------------------------------------

def read_settings(db_path: str) -> dict:
    return load_settings(db_path, SETTINGS_KEY, DEFAULT_SETTINGS)


def write_settings(db_path: str, settings: dict):
    save_settings(db_path, SETTINGS_KEY, settings)


def public_settings(settings: dict) -> dict:
    return {k: settings[k] for k in DEFAULT_SETTINGS}


def ready(settings: dict) -> bool:
    return bool(settings["enabled"])


# --- The tools -----------------------------------------------------------------------

def _locate(tool: str) -> Optional[List[str]]:
    path = shutil.which(TOOLS[tool]["command"])
    return [path] if path else None


def _environment() -> dict:
    # Ookla's tool crashes without a home directory, which a service may lack.
    return {"HOME": tempfile.gettempdir(), **os.environ}


def find(tool: str) -> dict:
    """{"command", "version"} of an installed tool; an ApiError saying what is missing."""
    about = TOOLS[tool]
    missing = ApiError(f"{about['command']} is not installed on the dashboard's machine, or not in its PATH")
    command = _locate(tool)
    if not command:
        raise missing
    try:
        done = subprocess.run(command + ["--version"], capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=10, stdin=subprocess.DEVNULL, env=_environment())
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ApiError(f"{about['command']} does not run: {e}")
    said = (done.stdout.strip() or done.stderr.strip()).split("\n")[0].strip()
    if tool == "ookla" and "ookla" not in said.lower():
        raise ApiError("the speedtest command on the dashboard's machine is not Ookla's (the older speedtest-cli "
                       "has the same name)")
    if done.returncode:
        raise ApiError(f"{about['command']} does not run: {said[:200] or f'exit code {done.returncode}'}")
    return {"command": command, "version": said[:80]}


def _num(value) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        return None
    return float(value)


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _measured(down, up, **rest) -> dict:
    if not down or down < 0 or up is None or up < 0:
        raise ApiError("the test ended without a speed")
    return {"down": down, "up": up, **rest}


def parse_librespeed(out: str) -> dict:
    try:
        data = json.loads(out)
    except ValueError:
        raise ApiError("librespeed-cli's answer was not a result")
    if isinstance(data, list):
        data = data[0] if data else None
    if not isinstance(data, dict):
        raise ApiError("no LibreSpeed server answered")
    down, up = _num(data.get("download")), _num(data.get("upload"))
    return _measured(
        down * 1e6 if down is not None else None, up * 1e6 if up is not None else None,
        ping=_num(data.get("ping")), jitter=_num(data.get("jitter")), loss=None,
        bytes=(_num(data.get("bytes_received")) or 0) + (_num(data.get("bytes_sent")) or 0),
        server=str(_dict(data.get("server")).get("name") or "")[:80],
        isp=str(_dict(data.get("client")).get("org") or "")[:60])


def _json_lines(out: str) -> List[dict]:
    lines = []
    for line in out.splitlines():
        try:
            lines.append(_dict(json.loads(line)))
        except ValueError:
            continue
    return lines


def parse_ookla(out: str) -> dict:
    data = next((d for d in _json_lines(out) if d.get("type") == "result"), None)
    if data is None:
        raise ApiError("Ookla's tool gave no result")
    download, upload, ping, server = (_dict(data.get(k)) for k in ("download", "upload", "ping", "server"))
    down, up = _num(download.get("bandwidth")), _num(upload.get("bandwidth"))
    return _measured(
        down * 8 if down is not None else None, up * 8 if up is not None else None,
        ping=_num(ping.get("latency")), jitter=_num(ping.get("jitter")), loss=_num(data.get("packetLoss")),
        bytes=(_num(download.get("bytes")) or 0) + (_num(upload.get("bytes")) or 0),
        server=", ".join(str(p) for p in (server.get("name"), server.get("location")) if p)[:80],
        isp=str(data.get("isp") or "")[:60])


PARSERS = {"librespeed": parse_librespeed, "ookla": parse_ookla}


def _reason(out: str, err: str, code: int) -> str:
    """Why a tool gave up: its last JSON error, else the last line it wrote."""
    for d in reversed(_json_lines(out + "\n" + err)):
        said = d.get("message") or d.get("error")
        if isinstance(said, str) and said:
            return said[:200]
    lines = [line.strip() for line in (err + "\n" + out).splitlines() if line.strip()]
    return lines[-1][:200] if lines else f"exit code {code}"


class Runner:
    """The one test that may be running."""

    def __init__(self):
        self.started: Optional[float] = None
        self._lock = threading.Lock()
        self._process: Optional[subprocess.Popen] = None

    def claim(self, now: float) -> bool:
        """Take the only place; False while a test runs. release() gives it back."""
        with self._lock:
            if self.started is not None:
                return False
            self.started = now
            return True

    def release(self):
        self.started = None

    def stop(self):
        """End a running test, when the dashboard stops."""
        process = self._process
        if process:
            process.kill()

    def measure(self, settings: dict) -> dict:
        """Run the test and wait for it. An ApiError says why there is no result."""
        tool = settings["tool"]
        if tool == "ookla" and not settings["accept_ookla"]:
            raise ApiError("Ookla's licence has not been accepted under Settings")
        about = TOOLS[tool]
        command = find(tool)["command"]
        try:
            process = subprocess.Popen(command + about["args"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                                       env=_environment())
        except OSError as e:
            raise ApiError(f"{about['command']} does not run: {e}")
        self._process = process
        try:
            out, err = process.communicate(timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            raise ApiError(f"stopped: the test had not finished after {TIMEOUT} seconds")
        finally:
            self._process = None
        if process.returncode:
            raise ApiError(_reason(out, err, process.returncode))
        return PARSERS[tool](out)

    def test(self, settings: dict, started_by: str, now: float) -> dict:
        """One test's row for the history, whether it worked or not."""
        row = {"at": now, "tool": settings["tool"], "started_by": started_by, "ok": True, "error": ""}
        try:
            return {**row, **self.measure(settings)}
        except ApiError as e:
            return {**row, "ok": False, "error": str(e)}
        except Exception as e:      # whatever a tool does, the run is recorded
            return {**row, "ok": False, "error": f"unexpected error: {e}"[:200]}


# --- History ------------------------------------------------------------------------

COLUMNS = ("at", "tool", "started_by", "ok", "down", "up", "ping", "jitter", "loss", "bytes", "server", "isp",
           "error")


def record(db_path: str, row: dict):
    values = {"server": "", "isp": "", **row}
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(f"INSERT INTO native_speed ({', '.join(COLUMNS)}) VALUES ({', '.join('?' * len(COLUMNS))})",
                     [values.get(c) for c in COLUMNS])
        conn.execute("DELETE FROM native_speed WHERE at < ?", (row["at"] - DAYS * 86400,))


def history(db_path: str, tool: str, now: float) -> List[dict]:
    """The last 30 days of one tool's tests, oldest first."""
    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(f"SELECT id, {', '.join(COLUMNS)} FROM native_speed WHERE tool = ? AND at >= ? "
                            "ORDER BY at, id", (tool, now - DAYS * 86400)).fetchall()
    return [{**dict(r), "ok": bool(r["ok"])} for r in rows]


def summary(results: List[dict]) -> dict:
    """The medians of the tests that completed."""
    done = [r for r in results if r["ok"] and r["down"] is not None]

    def med(key):
        values = [r[key] for r in done if r[key] is not None]
        return statistics.median(values) if values else None
    return {"tests": len(results), "failed": sum(not r["ok"] for r in results),
            "down": med("down"), "up": med("up"), "ping": med("ping")}


def problem(results: List[dict], slow_pct: float) -> Optional[str]:
    """Why the latest test is worth an alert, or None."""
    if not results:
        return None
    last = results[-1]
    if not last["ok"]:
        return "failed"
    typical = summary(results[:-1])["down"]
    if typical and last["down"] is not None and last["down"] < typical * slow_pct / 100:
        return "slow"
    return None


def last_run(db_path: str) -> Optional[float]:
    with closing(sqlite3.connect(db_path)) as conn:
        return conn.execute("SELECT MAX(at) FROM native_speed").fetchone()[0]


def next_run(settings: dict, last: Optional[float], now: float) -> Optional[float]:
    """When the schedule's next test is due (at once if none has run yet), or
    None without a schedule. Counted from the last test, scheduled or not."""
    if not ready(settings) or not settings["every_hours"]:
        return None
    if last is None or last > now + 60:       # the clock was set back: do not wait for it to catch up
        return now
    return max(now, last + settings["every_hours"] * 3600)
