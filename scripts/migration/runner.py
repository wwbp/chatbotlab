#!/usr/bin/env python3
"""runner: run dbcopy unattended, with a time limit per step and retries.

The in-AWS migration task runs this (infra/terraform/migration.tf; runbook:
docs/deployment/data-migration.rst). Commands:

    check            preflight --allow-non-empty-target (reads both sides)
    copy             preflight --require-quiesced, snapshot-check, dump,
                     restore, verify: the whole copy, in one run directory
    sql ROLE TEXT    run TEXT on the source (read-only session) or the target;
                     prints only how many rows it returned, never their contents

Each dbcopy step gets --timeout seconds; then it and its database clients are
stopped. Only a timeout is retried, up to --retries more times: exit 1 is a
finding (verify's 1 is a real difference) and exit 2 a refusal or crash, and
repeating either proves nothing. Before a restore is retried, reset-target
empties the partial load (dbcopy refuses that unless it is safe).

Exit status: that of the first step that did not succeed (dbcopy's 1 or 2),
124 if a step still timed out on its last attempt, 0 when everything passed.
Connections come from the MIG_* environment, as for dbcopy; no configured
password is ever printed.
"""

import argparse
import contextlib
import importlib.util
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

DBCOPY = Path(__file__).with_name("dbcopy.py")
TIMED_OUT = 124
GRACE = 30  # seconds between SIGTERM and SIGKILL; under the task's stopTimeout
# Before a restore retry: the stopped restore's session can stay open on the
# server for a while, and reset-target refuses while it does.
RESET_POLLS = 10
RESET_WAIT = 30
BUSY = "other session(s) are connected"
_running = []
record_dir = None  # printed if the task is stopped


def scrub(text):
    for role in ("SOURCE", "TARGET"):
        secret = os.environ.get(f"MIG_{role}_PASSWORD")
        if secret:
            text = text.replace(secret, "***")
    return text


def say(message, stream=None):
    stream = stream or sys.stdout
    stream.write(scrub(message) + "\n")
    stream.flush()


def _stop(proc):
    """SIGTERM the step's whole process group (dbcopy stops its clients and
    logs the interruption), then SIGKILL whatever is left."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(GRACE)
    except ProcessLookupError:
        return
    except subprocess.TimeoutExpired:
        pass
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()


def run_once(argv, timeout, lines=None):
    proc = subprocess.Popen(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        start_new_session=True,
    )
    _running.append(proc)

    def pump():
        for line in proc.stdout:
            say(line.rstrip("\n"))
            if lines is not None:
                lines.append(line)

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    try:
        code = proc.wait(timeout)
    except subprocess.TimeoutExpired:
        _stop(proc)
        code = TIMED_OUT
    finally:
        _running.remove(proc)
    reader.join(5)
    if code < 0:  # killed by a signal (OOM, kill -9): a crash, never retried
        say(f"runner: step killed by {signal.Signals(-code).name}")
        code = 2
    return code


def dbcopy(args, step, *options):
    # -u: unbuffered, so a step's last lines reach the log even if it is killed
    return [
        sys.executable,
        "-u",
        str(DBCOPY),
        "--run-dir",
        str(args.run_dir),
        step,
        *options,
    ]


def run_step(args, step, *options, before_retry=None):
    attempts = args.retries + 1
    for attempt in range(1, attempts + 1):
        say(f"runner: {step} (attempt {attempt}/{attempts}, limit {args.timeout}s)")
        started = time.monotonic()
        code = run_once(dbcopy(args, step, *options), args.timeout)
        elapsed = time.monotonic() - started
        if code != TIMED_OUT:
            say(f"runner: {step} exit {code} after {elapsed:.0f}s")
            return code
        say(f"runner: {step} TIMED OUT after {elapsed:.0f}s and was stopped")
        if attempt < attempts and before_retry and before_retry() != 0:
            say(f"runner: cannot clean up for another {step} attempt; stopping")
            return 2
    return TIMED_OUT


def copy(args):
    confirm = f"{os.environ.get('MIG_TARGET_HOST', '')}/{os.environ.get('MIG_TARGET_DATABASE', '')}"

    def reset():
        for poll in range(1, RESET_POLLS + 1):
            lines = []
            say(f"runner: reset-target (try {poll}/{RESET_POLLS})")
            command = dbcopy(args, "reset-target", "--confirm", confirm)
            code = run_once(command, args.timeout, lines)
            if (
                code != 2
                or not any(BUSY in line for line in lines)
                or poll == RESET_POLLS
            ):
                return code
            say(
                f"runner: the stopped restore's session is still open; waiting {RESET_WAIT}s"
            )
            time.sleep(RESET_WAIT)
        return 2

    snapshot = os.environ.get("MIG_SNAPSHOT_ID", "")
    for step, options, before_retry in (
        ("preflight", ["--require-quiesced"], None),
        ("snapshot-check", ["--snapshot-id", snapshot, "--snapshot-verified"], None),
        ("dump", [], None),
        ("restore", [], reset),
        ("verify", [], None),
    ):
        code = run_step(args, step, *options, before_retry=before_retry)
        if code:
            return code
    return 0


def sql(args):
    """One SQL text through dbcopy's own session handling: READ ONLY on the
    source (the server enforces it), writable only on the target."""
    spec = importlib.util.spec_from_file_location("dbcopy", DBCOPY)
    tool = importlib.util.module_from_spec(spec)
    sys.modules["dbcopy"] = tool
    spec.loader.exec_module(tool)

    def expire(*_):
        raise TimeoutError

    signal.signal(signal.SIGALRM, expire)
    signal.alarm(args.timeout)
    try:
        conn = tool.connect(args.role)
        say(f"runner: sql on {args.role} {conn.host}/{conn.database}")
        rows = tool.query(conn, args.text, writable=args.role == "target")
    except TimeoutError:
        tool._stop_children()  # noqa: SLF001 - dbcopy's own cleanup
        say(f"runner: sql TIMED OUT after {args.timeout}s and was stopped")
        return TIMED_OUT
    except tool.Refuse as error:
        say(f"REFUSED: {error}", sys.stderr)
        return 2
    finally:
        signal.alarm(0)
    # Only the count: the task log (CloudWatch) must never hold row contents,
    # which can be participant data. Write checks as "returns no rows".
    say(f"runner: sql returned {len(rows)} row(s)")
    return 0


def print_record(run_dir):
    """The run directory dies with the task: its log and reports go to the
    task's log instead (dbcopy wrote them scrubbed, with keys hashed)."""
    for path in [run_dir / "run.log", *sorted(run_dir.glob("*-report.json"))]:
        if path.exists():
            say(f"runner: ---- {path.name} ----")
            say(path.read_text().rstrip("\n"))


def terminate(signum, _frame):
    """The task is being stopped: stop the step too, keep the record, fail."""
    for proc in _running:
        _stop(proc)
    if record_dir is not None:
        print_record(record_dir)
    say(f"RUNNER FAILED: stopped by {signal.Signals(signum).name}", sys.stderr)
    sys.exit(2)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--run-dir", type=Path, default=Path("migration-run"))
    parser.add_argument("--timeout", type=int, default=3600, help="seconds per step")
    parser.add_argument("--retries", type=int, default=2, help="after a timeout only")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check")
    commands.add_parser("copy")
    query = commands.add_parser("sql")
    query.add_argument("role", choices=["source", "target"])
    query.add_argument("text")
    args = parser.parse_args(argv)

    signal.signal(signal.SIGTERM, terminate)
    if args.command == "sql":
        code = sql(args)
    else:
        global record_dir  # read by the SIGTERM handler
        record_dir = args.run_dir
        if args.command == "check":
            code = run_step(args, "preflight", "--allow-non-empty-target")
        else:
            code = copy(args)
        print_record(args.run_dir)
    if code:
        say(f"RUNNER FAILED: {args.command} exit {code}", sys.stderr)
    else:
        say(f"RUNNER OK: {args.command}")
    return code


if __name__ == "__main__":
    sys.exit(main())
