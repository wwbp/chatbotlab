"""
api/entrypoint.sh starts the web server and, in the background, runs
`manage.py expire_database_access` every 15 minutes, where a bastion exists.

The script is run for real, with `python` and `sleep` replaced by stubs that
write to a log (and a `sleep` that takes a moment instead of 15 minutes).
"""

import contextlib
import os
import shutil
import signal
import subprocess
from pathlib import Path

ENTRYPOINT = Path(__file__).resolve().parents[2] / "entrypoint.sh"


def _stub(path, body):
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)


def _run(tmp_path, python_stub, **env):
    """Run the script with a web server that lasts 2 seconds. Returns the
    stubs' log lines, stdout and stderr."""
    log = tmp_path / "log"
    real_sleep = shutil.which("sleep")
    stubs = tmp_path / "bin"
    stubs.mkdir()
    _stub(stubs / "python", f'echo "python $*" >> {log}\n{python_stub}')
    _stub(stubs / "sleep", f'echo "sleep $*" >> {log}\nexec {real_sleep} 0.3')
    web = f"echo web >> {log}; exec {real_sleep} 2; "

    process = subprocess.Popen(
        ["bash", str(ENTRYPOINT), "sh", "-c", web],
        cwd=tmp_path,
        env={"PATH": f"{stubs}:{os.environ['PATH']}", **env},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        # The web server's exit is the script's: the loop does not hold it up.
        assert process.wait(timeout=20) == 0
    finally:
        # In a container the loop dies with the web server; here it must be told.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
    stdout, stderr = process.communicate()
    return log.read_text().splitlines(), stdout, stderr


def test_without_a_bastion_it_says_so_once_and_runs_no_expiry(tmp_path):
    lines, stdout, _ = _run(tmp_path, "")

    assert "web" in lines
    assert not any("expire_database_access" in line for line in lines)
    assert not any(line.startswith("sleep") for line in lines)
    assert stdout.count("Database access is not set up") == 1


def test_expiry_runs_on_a_timer_beside_the_web_server(tmp_path):
    # Every expiry run fails: the loop must carry on, and the web server too.
    # So does making the SQL page's database login: the app still starts.
    lines, stdout, stderr = _run(
        tmp_path,
        'case "$*" in *expire_database_access*) echo "expiry output"; exit 1;; esac\n'
        'case "$*" in *ensure_sql_page_login*) exit 1;; esac',
        DB_BASTION_SECURITY_GROUP_ID="sg-0bastion",
    )

    expiry = "python manage.py expire_database_access"
    # Start-up first, the web server next, and only then, after one interval of
    # 15 minutes, the first expiry run.
    assert lines[:4] == [
        "python manage.py migrate --noinput",
        "python manage.py ensure_sql_page_login",
        "python manage.py collectstatic --noinput",
        "python manage.py load_bots",
    ]
    assert "ensure_sql_page_login failed" in stderr
    lines = lines[4:]
    assert sorted(lines[:2]) == ["sleep 900", "web"]
    assert lines[2] == expiry
    # A failed run is reported and the next one still happens.
    assert lines.count(expiry) >= 2
    assert {line for line in lines if line.startswith("sleep")} == {"sleep 900"}
    assert "expiry output" in stdout
    assert "expire_database_access failed" in stderr


def test_logins_move_to_the_bastion_before_the_web_server_starts(tmp_path):
    # The move fails: the web server must start all the same.
    lines, _, stderr = _run(
        tmp_path,
        'case "$*" in *--move-logins*) exit 1;; esac',
        DB_BASTION_SECURITY_GROUP_ID="sg-0bastion",
        DB_BASTION_PRIVATE_IP="10.0.1.5",
    )

    move = "python manage.py expire_database_access --move-logins"
    assert lines.count(move) == 1
    assert lines.index(move) < lines.index("web")
    assert "--move-logins failed" in stderr
