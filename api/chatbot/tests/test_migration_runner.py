"""scripts/migration/runner.py: time limits, retries and exit codes.

The runner drives dbcopy inside the in-AWS migration task. These tests swap
dbcopy for a fake whose behaviour per step is scripted, so no database is
needed: every step can be made to pass, fail, refuse, hang or leak a secret.
"""

import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "migration" / "runner.py"
SECRET = "-".join(["fake", "secret", "never", "printed"])

FAKE = """
import json, os, pathlib, subprocess, sys, time
step = sys.argv[3]
calls = pathlib.Path(os.environ["FAKE_CALLS"])
with calls.open("a") as f:
    f.write(step + "\\n")
n = calls.read_text().split().count(step)
plan = json.loads(os.environ["FAKE_PLAN"]).get(step, [0])
what = plan[min(n, len(plan)) - 1]
if what == "hang":
    child = subprocess.Popen(["sleep", "600"])
    pathlib.Path(os.environ["FAKE_CALLS"] + ".pid").write_text(str(child.pid))
    time.sleep(600)
if what == "printhang":
    print("progress-before-hang")  # no flush: the runner must run us unbuffered
    time.sleep(600)
if what == "selfkill":
    import signal
    os.kill(os.getpid(), signal.SIGKILL)
if what == "leak":
    print("password", os.environ.get("MIG_TARGET_PASSWORD"), flush=True)
    what = 0
if what == "leakerr":
    print("password", os.environ.get("MIG_TARGET_PASSWORD"), file=sys.stderr, flush=True)
    what = 0
if what == "busy":
    print("REFUSED: 1 other session(s) are connected to the target database; it may be in use.")
    what = 2
sys.exit(what)
"""


@pytest.fixture
def runner(tmp_path, monkeypatch):
    if not SCRIPT.parent.exists():
        pytest.skip("needs scripts/migration/, which is outside api/")
    spec = importlib.util.spec_from_file_location("migration_runner", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    fake = tmp_path / "dbcopy.py"
    fake.write_text(FAKE)
    monkeypatch.setattr(module, "DBCOPY", fake)
    monkeypatch.setattr(module, "GRACE", 1)
    monkeypatch.setattr(module, "RESET_WAIT", 0, raising=False)
    monkeypatch.setenv("FAKE_CALLS", str(tmp_path / "calls"))
    monkeypatch.setenv("MIG_TARGET_HOST", "target.example")
    monkeypatch.setenv("MIG_TARGET_DATABASE", "chatbot_db")
    monkeypatch.setenv("MIG_TARGET_PASSWORD", SECRET)
    monkeypatch.setenv("MIG_SOURCE_PASSWORD", SECRET + "-source")
    monkeypatch.setenv("MIG_SNAPSHOT_ID", "chatbotlab-test-migration-source")

    def run(plan, *args):
        monkeypatch.setenv("FAKE_PLAN", json.dumps(plan))
        code = module.main(["--run-dir", str(tmp_path / "run"), *args])
        calls_file = tmp_path / "calls"
        calls = calls_file.read_text().split() if calls_file.exists() else []
        return code, calls

    run.module = module
    return run


COPY = ["preflight", "snapshot-check", "dump", "restore", "verify"]


def test_copy_runs_every_step_in_order(runner, capfd):
    code, calls = runner({}, "copy")
    assert (code, calls) == (0, COPY)
    assert "RUNNER OK" in capfd.readouterr().out


def test_verify_difference_is_never_retried(runner, capfd):
    code, calls = runner({"verify": [1, 0]}, "--retries", "3", "copy")
    assert code == 1
    assert calls.count("verify") == 1
    assert "RUNNER FAILED" in capfd.readouterr().err


def test_refusal_is_not_retried(runner):
    code, calls = runner({"dump": [2, 0]}, "--retries", "3", "copy")
    assert code == 2
    assert calls == ["preflight", "snapshot-check", "dump"]


def test_timeout_is_retried(runner):
    code, calls = runner(
        {"dump": ["hang", 0]}, "--timeout", "1", "--retries", "1", "copy"
    )
    assert code == 0
    assert calls == ["preflight", "snapshot-check", "dump", "dump", "restore", "verify"]


def test_restore_retry_resets_the_target_first(runner):
    code, calls = runner(
        {"restore": ["hang", 0]}, "--timeout", "1", "--retries", "1", "copy"
    )
    assert code == 0
    assert calls[3:] == ["restore", "reset-target", "restore", "verify"]


def test_restore_is_not_retried_when_reset_fails(runner):
    plan = {"restore": ["hang", 0], "reset-target": [2]}
    code, calls = runner(plan, "--timeout", "1", "--retries", "1", "copy")
    assert code == 2
    assert calls[3:] == ["restore", "reset-target"]


def test_timeout_after_last_retry_fails_loudly(runner, capfd):
    code, calls = runner({"dump": ["hang"]}, "--timeout", "1", "--retries", "2", "copy")
    assert code == 124
    assert calls.count("dump") == 3
    assert "restore" not in calls
    assert "RUNNER FAILED" in capfd.readouterr().err


def test_timeout_stops_the_step_and_its_children(runner, tmp_path):
    runner({"preflight": ["hang"]}, "--timeout", "1", "--retries", "0", "check")
    pid = int((tmp_path / "calls.pid").read_text())
    time.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_step_output_reaches_the_log_before_a_timeout(runner, capfd):
    runner({"preflight": ["printhang"]}, "--timeout", "1", "--retries", "0", "check")
    assert "progress-before-hang" in capfd.readouterr().out


def test_a_step_killed_by_a_signal_is_a_crash_not_retried(runner, capfd):
    code, calls = runner({"dump": ["selfkill", 0]}, "--retries", "3", "copy")
    assert code == 2
    assert calls.count("dump") == 1
    assert "RUNNER FAILED" in capfd.readouterr().err


def test_restore_retry_waits_for_sessions_to_drain(runner):
    plan = {"restore": ["hang", 0], "reset-target": ["busy", "busy", 0]}
    code, calls = runner(plan, "--timeout", "1", "--retries", "1", "copy")
    assert code == 0
    assert calls[3:] == [
        "restore",
        "reset-target",
        "reset-target",
        "reset-target",
        "restore",
        "verify",
    ]


def test_reset_waits_between_polls(runner, monkeypatch):
    slept = []
    monkeypatch.setattr(runner.module, "RESET_WAIT", 7)
    real_sleep = time.sleep  # subprocess's own waits sleep too

    def sleep(seconds):
        if seconds == 7:
            slept.append(seconds)
        else:
            real_sleep(seconds)

    monkeypatch.setattr(runner.module.time, "sleep", sleep)
    plan = {"restore": ["hang", 0], "reset-target": ["busy", "busy", 0]}
    code, _ = runner(plan, "--timeout", "1", "--retries", "1", "copy")
    assert code == 0
    assert slept == [7, 7]


def test_reset_polling_is_bounded(runner, monkeypatch):
    monkeypatch.setattr(runner.module, "RESET_POLLS", 3)
    plan = {"restore": ["hang", 0], "reset-target": ["busy"]}
    code, calls = runner(plan, "--timeout", "1", "--retries", "1", "copy")
    assert code == 2
    assert calls.count("reset-target") == 3
    assert calls.count("restore") == 1


def test_a_stopped_task_still_prints_the_record(runner, tmp_path, capfd):
    run_dir = tmp_path / "stopped"
    run_dir.mkdir()
    (run_dir / "run.log").write_text('{"step": "dump", "status": "RECORDED"}\n')
    runner.module.record_dir = run_dir
    with pytest.raises(SystemExit) as exit_info:
        runner.module.terminate(15, None)
    assert exit_info.value.code == 2
    assert "RECORDED" in capfd.readouterr().out


def test_check_is_a_read_only_preflight(runner):
    code, calls = runner({}, "check")
    assert (code, calls) == (0, ["preflight"])


def test_no_secret_is_ever_printed(runner, capfd):
    code, _ = runner({"verify": ["leak"]}, "copy")
    out = capfd.readouterr()
    assert code == 0
    assert SECRET not in out.out + out.err
    assert "password ***" in out.out


def test_stderr_is_scrubbed_too(runner, capfd):
    code, _ = runner({"verify": ["leakerr"]}, "copy")
    out = capfd.readouterr()
    assert code == 0
    assert SECRET not in out.out + out.err
    assert "password ***" in out.out


def test_sql_without_connection_settings_refuses(runner, monkeypatch, capfd):
    monkeypatch.setattr(runner.module, "DBCOPY", SCRIPT.with_name("dbcopy.py"))
    monkeypatch.delenv("MIG_TARGET_HOST")
    code, _ = runner({}, "sql", "target", "SELECT 1")
    assert code == 2
    assert SECRET not in capfd.readouterr().out


FAKE_MODULE = """
class Refuse(Exception):
    pass

class Conn:
    host, database = "target.example", "chatbot_db"

def connect(role):
    return Conn()

def query(conn, sql, writable=False):
    return [["1", "PARTICIPANT_TEXT_123"], ["2", None]]

def _stop_children():
    pass
"""


def test_sql_never_prints_row_contents(runner, monkeypatch, tmp_path, capfd):
    # The task's log is CloudWatch, readable more widely than study data:
    # a query's rows (participant text) must never reach it, only a count.
    fake = tmp_path / "fake_dbcopy_module.py"
    fake.write_text(FAKE_MODULE)
    monkeypatch.setattr(runner.module, "DBCOPY", fake)
    code, _ = runner({}, "sql", "source", "SELECT id, text FROM chatbot_utterance")
    out = capfd.readouterr()
    assert code == 0
    assert "PARTICIPANT_TEXT_123" not in out.out + out.err
    assert "2 row(s)" in out.out


REFUSING_MODULE = """
class Refuse(Exception):
    pass

def connect(role):
    import os
    raise Refuse("cannot log in with " + os.environ["MIG_TARGET_PASSWORD"])

def _stop_children():
    pass
"""


def test_runner_own_stderr_messages_are_scrubbed(runner, monkeypatch, tmp_path, capfd):
    fake = tmp_path / "refusing_dbcopy_module.py"
    fake.write_text(REFUSING_MODULE)
    monkeypatch.setattr(runner.module, "DBCOPY", fake)
    code, _ = runner({}, "sql", "target", "SELECT 1")
    out = capfd.readouterr()
    assert code == 2
    assert SECRET not in out.out + out.err
    assert "cannot log in with ***" in out.err


def test_unknown_command_is_refused(runner):
    with pytest.raises(SystemExit) as exit_info:
        runner({}, "drop-everything")
    assert exit_info.value.code == 2


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
