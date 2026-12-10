"""
api/entrypoint.sh starts the web server and, in the background, runs
`manage.py expire_database_access` every 15 minutes.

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


def test_expiry_runs_on_a_timer_beside_the_web_server(tmp_path):
    log = tmp_path / "log"
    real_sleep = shutil.which("sleep")
    stubs = tmp_path / "bin"
    stubs.mkdir()
    # Every expiry run fails: the loop must carry on, and the web server too.
    # So does making the SQL page's database login: the app still starts.
    _stub(
        stubs / "python",
        f'echo "python $*" >> {log}\n'
        'case "$*" in *expire_database_access*) echo "expiry output"; exit 1;; esac\n'
        'case "$*" in *ensure_sql_page_login*) exit 1;; esac',
    )
    _stub(stubs / "sleep", f'echo "sleep $*" >> {log}\nexec {real_sleep} 0.3')
    web = f"echo web >> {log}; exec {real_sleep} 2; "

    process = subprocess.Popen(
        ["bash", str(ENTRYPOINT), "sh", "-c", web],
        cwd=tmp_path,
        env={"PATH": f"{stubs}:{os.environ['PATH']}"},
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

    lines = log.read_text().splitlines()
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
