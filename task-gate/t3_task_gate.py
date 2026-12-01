#!/usr/bin/env python3
"""Start a T3 Code scheduled task from outside T3, only when it should run.

Use it for a scheduled task that T3 never fires on its own (turned off, or a webhook task), started
by a systemd timer, cron or another script instead, so the check whether it should run never wakes
an agent. On every tick:

1. Takes a lock for the task, so overlapping ticks never both start it.
2. Defers when the task's thread already has a run in progress or queued. T3 queues a start
   behind a busy thread and then runs every queued start back to back, so a long run plus a few
   ticks would otherwise start the task several times in a row. A deferred tick enqueues
   nothing; the next tick decides again.
3. Defers when the task last started (actually started, not just queued) less than
   `period - slack` ago. The slack absorbs timer jitter, so a timer with the same period as the
   task does not skip every second tick.
4. Optionally runs a check command: exit 0 means there is work, 1 means nothing to do (the task
   is not started), anything else is an error.
5. Starts the task with `t3 rpc scheduledTasks.runNow`, or by POSTing its webhook (on the T3 whose
   database it reads, with no coalescing window), and records
   the start time, so a tick that comes before T3 has written the new run still sees it.

    t3-task-gate TASK_ID --period 30m [--slack 2m] [--webhook-url-file FILE] [--dry-run] [--json]
                 [-- CHECK_COMMAND ...]

Exit status: 0 when the task was started, deferred or had nothing to do; 1 on an error.
The same logic is importable: `from t3_task_gate import gate`.

Reads T3's state database ($T3_STATE_DB, default ~/.t3/userdata/statev2.sqlite) read-only and
relies on its internal table layout, so a T3 Code update can break it.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

DEFAULT_DB = Path.home() / ".t3/userdata/statev2.sqlite"
DEFAULT_STATE_DIR = Path.home() / ".local/state/t3-task-gate"
MAX_SLACK = 120.0
PENDING_GRACE = 120.0  # how long a start may take to show up in the database


def t3_cli() -> str:
    return os.environ.get("T3_CLI") or shutil.which("t3") or str(Path.home() / ".t3/bin/t3")


def parse_duration(text: str) -> float:
    """'90s', '30m', '2h' or '0' to seconds."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smh]?)\s*", text)
    if not m or (not m.group(2) and float(m.group(1)) != 0):
        raise ValueError(f"duration needs a unit (s, m or h): {text!r}")
    return float(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600}[m.group(2)]


def default_slack(period: float) -> float:
    return min(MAX_SLACK, period / 5)


def _epoch(iso: str | None) -> float | None:
    if not iso:
        return None
    return dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


@dataclass
class Result:
    status: str  # started | would-start | deferred | nothing-to-do
    reason: str = ""

    @property
    def started(self) -> bool:
        return self.status in ("started", "would-start")


class GateError(Exception):
    pass


def deferral(db_path: Path, task_id: str, period: float, slack: float, now: float,
             recorded_start: float | None = None) -> str | None:
    """Why the task must not start now, or None."""
    try:
        db = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True)
    except sqlite3.Error as e:
        raise GateError(f"cannot open {db_path}: {e}") from e
    try:
        row = db.execute("SELECT thread_id FROM scheduled_tasks WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            raise GateError(f"scheduled task {task_id} is missing")
        thread_id = row[0]
        prefix = f"scheduled-task-message:{task_id}:"
        # Runs this task started: in its own thread, or in a new thread per run.
        where = "instr(json_extract(payload_json, '$.userMessageId'), ?) = 1"
        args: tuple = (prefix,)
        if thread_id:
            where += " AND thread_id = ?"
            args += (thread_id,)
        own = db.execute(f"""
            SELECT json_extract(payload_json, '$.startedAt'), requested_at, completed_at
            FROM orchestration_v2_projection_runs WHERE {where}""", args).fetchall()
        if recorded_start is not None and now - recorded_start < PENDING_GRACE and not any(
                (_epoch(r[1]) or 0) >= recorded_start for r in own):
            return "the last start is not in T3's database yet"
        if thread_id:
            busy = db.execute("""
                SELECT min(requested_at) FROM orchestration_v2_projection_runs
                WHERE thread_id = ? AND completed_at IS NULL""", (thread_id,)).fetchone()[0]
        else:
            busy = min((r[1] for r in own if r[2] is None), default=None)
        if busy:
            return f"a run requested at {busy} is still in progress or queued"
    except sqlite3.Error as e:
        raise GateError(f"reading {db_path}: {e}") from e
    finally:
        db.close()
    starts = [_epoch(started or requested) for started, requested, _ in own]
    if recorded_start is not None:
        starts.append(recorded_start)
    last = max((s for s in starts if s is not None), default=None)
    if last is not None and now - last < period - slack:
        return f"it last started {(now - last) / 60:.1f} min ago (period {period / 60:g} min)"
    return None


def trigger(task_id: str, webhook_url: str | None = None, t3: str | None = None) -> None:
    if webhook_url:
        req = urllib.request.Request(webhook_url, data=b"{}", method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                r.read()
        except OSError as e:
            raise GateError(f"webhook POST failed: {e}") from e
        return
    try:
        r = subprocess.run([t3 or t3_cli(), "rpc", "scheduledTasks.runNow", json.dumps({"id": task_id})],
                           capture_output=True, text=True, timeout=60, check=True)
    except subprocess.CalledProcessError as e:
        raise GateError(f"runNow failed: {(e.stderr or e.stdout or '').strip()[:300]}") from e
    except (OSError, subprocess.SubprocessError) as e:
        raise GateError(f"runNow failed: {e}") from e
    try:
        task = json.loads(r.stdout).get("task") or {}
    except (ValueError, AttributeError):
        task = {}
    if not isinstance(task, dict):
        task = {}
    if task.get("lastRunStatus") == "failed":  # T3 answers the call but could not dispatch the run
        raise GateError(f"runNow failed: {task.get('lastRunError') or 'dispatch failed'}")


def _run_check(check: Sequence[str]) -> bool:
    try:
        rc = subprocess.run(list(check)).returncode
    except OSError as e:
        raise GateError(f"check command failed to start: {e}") from e
    if rc not in (0, 1):
        raise GateError(f"check command exited {rc}")
    return rc == 0


def gate(task_id: str, *, period: float, slack: float | None = None,
         check: Sequence[str] | Callable[[], bool] | None = None,
         before_start: Callable[[], None] | None = None,
         webhook_url: str | None = None, dry_run: bool = False,
         db_path: Path | None = None, state_dir: Path | None = None, t3: str | None = None,
         clock: Callable[[], float] = time.time) -> Result:
    """Start the task if it should run now. Raises GateError on errors.

    `check` is a command or a callable; false / exit 1 means nothing to do.
    `before_start` runs just before the start, also in a dry run, for example to switch the
    task's model (honoring the dry run itself).
    """
    slack = default_slack(period) if slack is None else slack
    db_path = Path(db_path or os.environ.get("T3_STATE_DB") or DEFAULT_DB)
    state_dir = Path(state_dir or DEFAULT_STATE_DIR)
    state_dir.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(task_id.encode()).hexdigest()[:16]
    state_path = state_dir / f"{key}.json"
    with (state_dir / f"{key}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            recorded = json.loads(state_path.read_text()).get("last_start")
        except (OSError, ValueError):
            recorded = None

        def why() -> str | None:
            return deferral(db_path, task_id, period, slack, clock(), recorded)

        if reason := why():
            return Result("deferred", reason)
        if check is not None:
            has_work = check() if callable(check) else _run_check(check)
            if not has_work:
                return Result("nothing-to-do")
            if reason := why():  # the check may have taken a while
                return Result("deferred", reason)
        if before_start:
            before_start()
            if reason := why():  # the hook may have taken a while
                return Result("deferred", reason)
        if dry_run:
            return Result("would-start")
        started_at = clock()
        trigger(task_id, webhook_url, t3)
        tmp = state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"task": task_id, "last_start": started_at}))
        tmp.replace(state_path)
        return Result("started")


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    check: list[str] | None = None
    if "--" in argv:
        i = argv.index("--")
        argv, check = argv[:i], argv[i + 1:] or None
    ap = argparse.ArgumentParser(prog="t3-task-gate", description=__doc__.split("\n\n")[0])
    ap.add_argument("task_id", help="scheduled task id (as in `t3 rpc scheduledTasks.subscribe`)")
    ap.add_argument("--period", required=True, type=parse_duration,
                    help="minimum time between actual starts, for example 30m")
    ap.add_argument("--slack", type=parse_duration,
                    help=f"timer jitter allowance (default period/5, at most {MAX_SLACK:g}s)")
    ap.add_argument("--webhook-url-file", type=Path,
                    help="POST the task's webhook URL read from this file instead of runNow")
    ap.add_argument("--state-dir", type=Path, default=None)
    ap.add_argument("--db", type=Path, default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    try:
        url = a.webhook_url_file.read_text().strip() if a.webhook_url_file else None
        res = gate(a.task_id, period=a.period, slack=a.slack, check=check, webhook_url=url,
                   dry_run=a.dry_run, db_path=a.db, state_dir=a.state_dir)
    except (GateError, OSError) as e:
        print(f"t3-task-gate: {a.task_id}: {e}", file=sys.stderr)
        return 1
    if a.json:
        print(json.dumps({"task": a.task_id, "status": res.status, "reason": res.reason}))
    else:
        print(f"{a.task_id}: {res.status}" + (f": {res.reason}" if res.reason else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
