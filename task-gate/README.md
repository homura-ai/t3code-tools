# task-gate

`t3-task-gate` starts a T3 Code scheduled task from outside T3, from a systemd timer, cron or
another script, and only when the task should run. T3 must never fire the task on its own: turn
a `runNow` task off in T3 (`enabled: false`), and leave a webhook task on, since T3 refuses
webhook deliveries to a disabled task. Every check runs before any agent is woken, so a tick with
nothing to do costs no model turn.

```sh
t3-task-gate TASK_ID --period 30m [--slack 2m] [--webhook-url-file FILE] [--dry-run] [--json]
             [-- CHECK_COMMAND ...]
```

On each tick it:

1. Takes a lock for the task, so overlapping ticks never both start it.
2. **Defers while the task's thread is busy.** If the thread has a run in progress or
   queued, nothing is started or queued. Starting a task on a busy thread queues the start,
   and T3 then runs every queued start back to back. A run that takes an hour on a 30-minute
   timer would otherwise start the task twice in a row when it ends. For a task that opens a
   new thread per run, only the task's own unfinished runs count.
3. **Spaces actual starts by `--period`.** The period runs from the time a run actually
   started, not from the time it was requested, so a run that waited in a queue counts from
   when it ran. `--slack` (default: a fifth of the period, at most 2 minutes) absorbs timer
   jitter, so a timer with the same interval as `--period` doesn't skip every second tick.
4. Runs the check command, if one is given after `--`. Exit 0 means there is work. Exit 1
   means nothing to do, and the task is not started. Any other exit status is an error. The
   check runs only when nothing above deferred the tick.
5. Starts the task with `t3 rpc scheduledTasks.runNow`. With `--webhook-url-file`, it POSTs
   the task's webhook instead; the URL stays out of the process list. Use that only for the T3
   whose database the gate reads, and without a webhook coalescing window
   (`dedupe.coalesceWindowSeconds`): a delivery T3 holds back has no run yet, so the gate cannot
   see it. A `runNow` that T3 answers with a failed dispatch is an error, not a start.
6. Records when it started the task, so a tick that comes before T3 has written the new run
   still defers.

A deferred tick does nothing else. The next tick decides again, so a task that was skipped
while busy starts on the first tick after its thread goes idle.

Exit status: 0 when the task was started, was deferred or had nothing to do; 1 on an error,
for example a missing task, an unreadable database, a failed start or a failing check. Output
is one line, or a JSON object with `--json`.

## Example: a systemd timer

```ini
# ~/.config/systemd/user/my-filing.service
[Service]
Type=oneshot
ExecStart=%h/.local/bin/t3-task-gate scheduled-task:abc --period 30m -- %h/bin/has-unfiled-results

# ~/.config/systemd/user/my-filing.timer
[Timer]
OnActiveSec=1min
OnUnitActiveSec=30min
[Install]
WantedBy=timers.target
```

## As a library

```python
import t3_task_gate

res = t3_task_gate.gate(task_id, period=30 * 60, check=lambda: bool(unfiled()),
                        before_start=lambda: switch_model(task_id))
print(res.status, res.reason)  # started | would-start | deferred | nothing-to-do
```

`before_start` runs right before the start, and also in a dry run, for example to move the task to
a model that has usage left; the gate checks again after it. `gate()` raises `GateError` on errors.

## How it relates to T3's own options

A webhook schedule's `dedupe.coalesceKey` and `coalesceWindowSeconds` merge webhook
deliveries that arrive within at most an hour of each other. They don't look at whether the
thread is busy or at when the task last actually ran, so they don't prevent the back-to-back
starts described above.

## Install and test

```sh
mkdir -p ~/.local/lib/t3-task-gate && cp t3_task_gate.py ~/.local/lib/t3-task-gate/
ln -sf ~/.local/lib/t3-task-gate/t3_task_gate.py ~/.local/bin/t3-task-gate
python3 -m unittest -v test_task_gate   # offline: temporary database and a fake t3 CLI
```

Python 3.10+ standard library. It needs the `t3` CLI (`$T3_CLI`, `t3` on `PATH`, or
`~/.t3/bin/t3`) unless it uses a webhook. State and locks go in
`~/.local/state/t3-task-gate/` (`--state-dir`).

## Limits

- It reads T3's state database (`$T3_STATE_DB`, default `~/.t3/userdata/statev2.sqlite`)
  read-only and relies on its internal tables (`scheduled_tasks`,
  `orchestration_v2_projection_runs`), so a T3 Code update can break it.
- A run that T3 leaves unfinished in its database, for example after a crash that T3 does
  not resume, keeps the task deferred until T3 marks it finished.
- It decides when to start a task, not what the task does. Rules like "only during active
  hours" or "only after an approval" belong in the check command.
