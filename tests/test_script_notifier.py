import asyncio
import json
import os
import sys
import time

import pytest

from matter_watchdog.notifier import NotificationError, ScriptNotifier

RECORDER = """
import json, sys
json.dump(sys.argv[1:], open(sys.argv[1], "w"))
"""


def script(tmp_path, body, name="mail.py"):
    path = tmp_path / name
    path.write_text(body)
    return [sys.executable, str(path)]


def run(coro):
    return asyncio.run(coro)


def test_message_is_the_last_argument_after_the_fixed_arguments(tmp_path):
    out = tmp_path / "args.json"
    cmd = script(tmp_path, RECORDER) + [str(out), "--to", "me@example.com"]
    run(ScriptNotifier(cmd).send("matterjs-server is down"))
    assert json.loads(out.read_text()) == [str(out), "--to", "me@example.com", "matterjs-server is down"]


def test_message_is_one_literal_argument_and_never_interpreted_by_a_shell(tmp_path):
    out = tmp_path / "args.json"
    pwned = tmp_path / "pwned"
    nasty = f'multi word; touch {pwned} && echo "$(touch {pwned})" `touch {pwned}` \'q\' ünï €\nsecond line'
    run(ScriptNotifier(script(tmp_path, RECORDER) + [str(out)]).send(nasty))
    assert json.loads(out.read_text()) == [str(out), nasty]     # byte-for-byte, a single argument
    assert not pwned.exists()                                    # nothing was executed


def test_nonzero_exit_is_reported_with_its_error_output(tmp_path):
    cmd = script(tmp_path, "import sys; sys.stderr.write('smtp: connection refused'); sys.exit(3)")
    with pytest.raises(NotificationError, match=r"status 3.*smtp: connection refused"):
        run(ScriptNotifier(cmd).send("x"))


def test_missing_program_is_reported(tmp_path):
    with pytest.raises(NotificationError, match="could not start"):
        run(ScriptNotifier([str(tmp_path / "does-not-exist.sh")]).send("x"))


def test_not_executable_file_is_reported(tmp_path):
    path = tmp_path / "plain.txt"
    path.write_text("hello")
    with pytest.raises(NotificationError, match="could not start"):
        run(ScriptNotifier([str(path)]).send("x"))


def test_a_hung_script_is_killed_after_the_timeout(tmp_path):
    marker = tmp_path / "pid"
    cmd = script(tmp_path, f"import os, time; open({str(marker)!r}, 'w').write(str(os.getpid())); time.sleep(60)")
    started = time.monotonic()
    with pytest.raises(NotificationError, match="timed out"):
        run(ScriptNotifier(cmd, timeout=0.5).send("x"))
    assert time.monotonic() - started < 5
    pid = int(marker.read_text())
    time.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)                                          # the process is really gone


def test_cancellation_does_not_leave_the_script_running(tmp_path):
    marker = tmp_path / "pid"
    cmd = script(tmp_path, f"import os, time; open({str(marker)!r}, 'w').write(str(os.getpid())); time.sleep(60)")

    async def scenario():
        task = asyncio.create_task(ScriptNotifier(cmd, timeout=30).send("x"))
        for _ in range(100):
            await asyncio.sleep(0.05)
            if marker.exists() and marker.read_text():
                break
        task.cancel()                                            # e.g. daemon shutdown or connection restored
        await asyncio.gather(task, return_exceptions=True)

    run(scenario())
    pid = int(marker.read_text())
    time.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
