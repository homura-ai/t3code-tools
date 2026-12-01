"""Offline tests: a temporary state database with T3's run tables and a fake `t3` CLI."""

import datetime as dt
import http.server
import json
import multiprocessing
import os
import sqlite3
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path

import t3_task_gate as g

TASK = "scheduled-task:command:mcp:x:schedule-task:filing"
THREAD = "thread:project:p:t"
T0 = 1_800_000_000.0


def iso(epoch):
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat().replace("+00:00", "Z")


class Env:
    def __init__(self, root: Path, thread=THREAD):
        self.root = root
        self.db = root / "statev2.sqlite"
        self.calls = root / "calls.log"
        self.t3 = root / "t3"
        self.t3.write_text(f"#!/bin/sh\necho \"$@\" >> {self.calls}\n")
        self.t3.chmod(self.t3.stat().st_mode | stat.S_IXUSR)
        c = sqlite3.connect(self.db)
        c.executescript("""
            CREATE TABLE scheduled_tasks (task_id TEXT PRIMARY KEY, thread_id TEXT);
            CREATE TABLE orchestration_v2_projection_runs (run_id TEXT PRIMARY KEY, thread_id TEXT,
              requested_at TEXT, completed_at TEXT, payload_json TEXT);
        """)
        c.execute("INSERT INTO scheduled_tasks VALUES (?, ?)", (TASK, thread))
        c.commit()
        c.close()
        self.n = 0

    def run(self, requested, started=None, completed=None, task=True, thread=THREAD):
        self.n += 1
        msg = f"scheduled-task-message:{TASK}:{int(requested * 1000)}:manual" if task else f"message:{self.n}"
        c = sqlite3.connect(self.db)
        c.execute("INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?)",
                  (f"run{self.n}", thread, iso(requested), completed and iso(completed),
                   json.dumps({"userMessageId": msg, "startedAt": started and iso(started)})))
        c.commit()
        c.close()
        return f"run{self.n}"

    def finish(self, run_id, at):
        c = sqlite3.connect(self.db)
        c.execute("UPDATE orchestration_v2_projection_runs SET completed_at = ? WHERE run_id = ?", (iso(at), run_id))
        c.commit()
        c.close()

    def gate(self, now, **kw):
        kw.setdefault("period", 1800)
        return g.gate(TASK, db_path=self.db, state_dir=self.root / "state", t3=str(self.t3),
                      clock=lambda: now, **kw)

    def starts(self):
        return self.calls.read_text().count("scheduledTasks.runNow") if self.calls.exists() else 0


class GateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = Env(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_idle_task_starts(self):
        self.assertEqual(self.env.gate(T0).status, "started")
        self.assertEqual(self.env.starts(), 1)
        self.assertIn(json.dumps({"id": TASK}), self.env.calls.read_text())

    def test_incident_replay_busy_ticks_never_queue(self):
        # A run in the task's thread lasts 61 minutes. Without the gate, the ticks at +30 and +60
        # queue behind it and both start back to back at +61. Here they defer, and one start follows.
        e = self.env
        long_run = e.run(T0, T0, task=False)
        for minutes in (30, 60):
            r = e.gate(T0 + minutes * 60)
            self.assertEqual(r.status, "deferred", r)
            self.assertIn("in progress or queued", r.reason)
        self.assertEqual(e.starts(), 0)
        e.finish(long_run, T0 + 61 * 60)
        self.assertEqual(e.gate(T0 + 90 * 60).status, "started")
        self.assertEqual(e.starts(), 1)

    def test_queued_run_counts_as_busy(self):
        self.env.run(T0, None)  # requested, not started yet
        self.assertEqual(self.env.gate(T0 + 3600).status, "deferred")

    def test_period_uses_actual_start_with_slack(self):
        e = self.env
        e.run(T0, T0 + 1, T0 + 120)
        self.assertEqual(e.gate(T0 + 600).status, "deferred")
        # Timer jitter: the next tick comes a few seconds before a full period after the start.
        self.assertEqual(e.gate(T0 + 1800 - 15).status, "started")

    def test_late_start_after_queue_sets_period(self):
        e = self.env
        e.run(T0, T0 + 3600, T0 + 3700)  # requested at T0, actually started an hour later
        r = e.gate(T0 + 3600 + 600)
        self.assertEqual(r.status, "deferred")
        self.assertIn("last started 10.0 min ago", r.reason)

    def test_recorded_start_covers_run_not_yet_written(self):
        e = self.env
        self.assertEqual(e.gate(T0).status, "started")
        # T3 has not written the run yet; a second tick right after must not start it again.
        self.assertEqual(e.gate(T0 + 5).status, "deferred")
        # Even with no period, until the run shows up (or the grace passes).
        r = e.gate(T0 + 5, period=0)
        self.assertEqual(r.status, "deferred")
        self.assertIn("not in T3's database yet", r.reason)
        e.run(T0 + 0.5, T0 + 1, T0 + 2)
        self.assertEqual(e.gate(T0 + 5, period=0).status, "started")
        self.assertEqual(e.starts(), 2)

    def test_rechecks_after_start_hook(self):
        e = self.env
        r = e.gate(T0, before_start=lambda: e.run(T0, T0))  # a run appears while the hook works
        self.assertEqual((r.status, e.starts()), ("deferred", 0))

    def test_failed_dispatch_is_an_error(self):
        reply = json.dumps({"task": {"lastRunStatus": "failed", "lastRunError": "no provider"}})
        self.env.t3.write_text(f"#!/bin/sh\necho '{reply}'\n")
        with self.assertRaises(g.GateError) as cm:
            self.env.gate(T0)
        self.assertIn("no provider", str(cm.exception))
        self.assertFalse(any((self.env.root / "state").glob("*.json")))

    def test_check_nothing_to_do_and_error(self):
        self.assertEqual(self.env.gate(T0, check=["false"]).status, "nothing-to-do")
        self.assertEqual(self.env.gate(T0, check=lambda: False).status, "nothing-to-do")
        with self.assertRaises(g.GateError):
            self.env.gate(T0, check=["sh", "-c", "exit 2"])
        self.assertEqual(self.env.starts(), 0)
        self.assertEqual(self.env.gate(T0, check=["true"]).status, "started")

    def test_check_not_run_while_deferred(self):
        self.env.run(T0, T0)
        called = []
        self.env.gate(T0 + 60, check=lambda: called.append(1) or True)
        self.assertEqual(called, [])

    def test_dry_run_starts_nothing_but_calls_hook(self):
        hook = []
        r = self.env.gate(T0, dry_run=True, before_start=lambda: hook.append(1))
        self.assertEqual((r.status, hook, self.env.starts()), ("would-start", [1], 0))
        self.assertEqual(self.env.gate(T0 + 1).status, "started")  # a dry run records nothing

    def test_missing_task_is_an_error(self):
        with self.assertRaises(g.GateError):
            g.gate("scheduled-task:nope", period=60, db_path=self.env.db,
                   state_dir=self.env.root / "state", t3=str(self.env.t3))

    def test_failed_start_records_nothing(self):
        self.env.t3.write_text("#!/bin/sh\necho boom >&2\nexit 1\n")
        with self.assertRaises(g.GateError) as cm:
            self.env.gate(T0)
        self.assertIn("boom", str(cm.exception))
        self.assertFalse(any((self.env.root / "state").glob("*.json")))

    def test_other_tasks_runs_do_not_count_for_period(self):
        self.env.run(T0, T0, T0 + 10, task=False)
        self.assertEqual(self.env.gate(T0 + 60).status, "started")

    def test_concurrent_ticks_start_once(self):
        e = self.env
        e.t3.write_text(f"#!/bin/sh\nsleep 0.3\necho \"$@\" >> {e.calls}\n")
        ctx = multiprocessing.get_context("fork")
        procs = [ctx.Process(target=lambda: e.gate(T0)) for _ in range(4)]
        for p in procs:
            p.start()
        for p in procs:
            p.join()
        self.assertEqual(e.starts(), 1)


class NewThreadTaskTest(unittest.TestCase):
    """A task that makes a new thread per run has no thread of its own to check."""

    def test_busy_and_period_from_own_runs(self):
        with tempfile.TemporaryDirectory() as d:
            e = Env(Path(d), thread=None)
            run = e.run(T0, T0, thread="thread:a")
            e.run(T0, T0, task=False, thread="thread:b")
            self.assertEqual(e.gate(T0 + 3600).status, "deferred")
            e.finish(run, T0 + 60)
            self.assertEqual(e.gate(T0 + 3600).status, "started")


class WebhookTest(unittest.TestCase):
    def test_posts_webhook(self):
        hits = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                hits.append(self.rfile.read(int(self.headers["Content-Length"])))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as d:
                e = Env(Path(d))
                url = f"http://127.0.0.1:{srv.server_port}/hook"
                self.assertEqual(e.gate(T0, webhook_url=url).status, "started")
                self.assertEqual((hits, e.starts()), ([b"{}"], 0))
        finally:
            srv.shutdown()
            srv.server_close()


class CliTest(unittest.TestCase):
    def test_durations(self):
        self.assertEqual(g.parse_duration("30m"), 1800)
        self.assertEqual(g.parse_duration("90s"), 90)
        self.assertEqual(g.parse_duration("0"), 0)
        with self.assertRaises(ValueError):
            g.parse_duration("30")
        self.assertEqual(g.default_slack(600), 120)
        self.assertEqual(g.default_slack(300), 60)

    def test_cli_json_and_error(self):
        with tempfile.TemporaryDirectory() as d:
            e = Env(Path(d))
            os.environ["T3_CLI"] = str(e.t3)
            try:
                args = [TASK, "--period", "30m", "--db", str(e.db), "--state-dir", str(e.root / "s")]
                self.assertEqual(g.main(args + ["--json", "--", "true"]), 0)
                self.assertEqual(e.starts(), 1)
                self.assertEqual(g.main(["scheduled-task:nope"] + args[1:]), 1)
            finally:
                del os.environ["T3_CLI"]


if __name__ == "__main__":
    unittest.main()
