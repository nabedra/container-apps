#!/usr/bin/env python3
"""Kill conversion after controller 1 has a snapshot, as controller 2 begins."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True
from verify import fingerprint


upgrade, nca, input_dir, review, output = (Path(arg).resolve() for arg in sys.argv[1:])
sources = [input_dir / machine for machine in ("m1", "m2", "m3", "m4")]
before = [fingerprint(source) for source in sources]
with tempfile.TemporaryDirectory(prefix="vmig-interrupt-", dir=output.parent) as temp:
    directory = Path(temp)
    marker = directory / "pause"
    wrapper = directory / "nca"
    wrapper.write_text(
        '#!/bin/sh\n'
        'case "$4" in\n'
        '  */0000000000000002/state.db)\n'
        '    printf "%s\\n" "$4" > "$VMIG_MARKER"\n'
        '    kill -STOP "$$" ;;\n'
        'esac\n'
        'exec "$VMIG_NCA" "$@"\n'
    )
    wrapper.chmod(0o700)
    env = dict(os.environ, VMIG_MARKER=str(marker), VMIG_NCA=str(nca))
    command = [sys.executable, str(upgrade), "--nca", str(wrapper)]
    for source in sources:
        command.extend(["--source", str(source)])
    command.extend(["--resolutions", str(review), "--fenced", "--output", str(output)])
    with subprocess.Popen(command, env=env, start_new_session=True,
                          stdout=subprocess.DEVNULL) as process:
        try:
            deadline = time.monotonic() + 30
            while not marker.is_file():
                assert process.poll() is None, f"converter exited {process.returncode}"
                assert time.monotonic() < deadline, "converter did not reach the interruption point"
                time.sleep(0.05)
            stage = Path(marker.read_text().strip()).parent.parent
            assert (stage / "0000000000000001" / "snapshot.db").is_file()
            assert not (stage / "0000000000000002" / "snapshot.db").exists()
            assert not output.exists()
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
        assert process.wait(timeout=10) == -signal.SIGKILL
        assert not output.exists()
        assert before == [fingerprint(source) for source in sources]
        print(json.dumps({
            "controller_1_snapshot_staged": True, "controller_2_snapshot_staged": False,
            "signal": "SIGKILL", "destination_published": False,
            "source_fingerprints_unchanged": True, "private_stage": stage.name,
        }))
