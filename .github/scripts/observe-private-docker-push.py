"""Capture Docker push through a PTY and emit only aggregate progress and a digest.

Adapted from the private push observer in chat-budget-ci.yml (e694841).
"""

import errno
import fcntl
import os
import pty
import re
import select
import struct
import subprocess
import sys
import termios
import time
import tty
diagnostics = os.fdopen(3, "w", buffering=1)

hard_limit = 165 * 60
stall_limit = 30 * 60
units = {b"B": 1, b"kB": 10**3, b"KB": 10**3, b"MB": 10**6,
         b"GB": 10**9, b"TB": 10**12}
csi = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]")
layer = re.compile(rb"([0-9a-f]{12,64}): (.+)")
progress = re.compile(rb"Pushing\s+(?:\[[=> .-]*\]\s*)?"
                      rb"([0-9]{1,12}(?:\.[0-9]{1,6})?)\s*([kKMGT]?B)"
                      rb"(?:\s*/\s*[0-9.]+\s*[kKMGT]?B)?(?:\s+(?:[0-9]+[hms])+)?")
digest_line = re.compile(re.escape(sys.argv[2].encode()) +
                         rb": digest: (sha256:[0-9a-f]{64}) size: [0-9]+")

def observe():
    master, slave = pty.openpty()
    try:
        tty.setraw(slave)
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 160, 0, 0))
        proc = subprocess.Popen(
            ["docker", "push", sys.argv[1]], stdin=subprocess.DEVNULL,
            stdout=slave, stderr=slave, start_new_session=True,
        )
    finally:
        os.close(slave)

    seen, done = set(), set()
    uploaded = {}
    pending = b""
    discarding = False
    digest = None
    digest_count = 0
    started = last_progress = time.monotonic()
    next_report = started + 30
    try:
        while True:
            now = time.monotonic()
            if seen and seen == done:
                stage = "FINALIZING"
            elif uploaded or done:
                stage = "LAYERS"
            else:
                stage = "PREPARE"
            # Only a layer with observed bytes and no completion can stall.
            stalled = bool(uploaded.keys() - done) and now - last_progress >= stall_limit
            if now >= next_report:
                print(f"TCR_PUSH_{stage} seconds={int(now-started)} "
                      f"layers={len(seen)} complete={len(done)} "
                      f"cli_bytes={sum(uploaded.values())} "
                      f"idle_seconds={int(now-last_progress)} "
                      f"stalled={int(stalled)}", file=diagnostics)
                next_report = now + 30
            if now - started >= hard_limit:
                print(f"FAIL: TCR_PUSH_{stage}_TIMEOUT", file=diagnostics)
                return 1
            if not select.select([master], [], [], min(1, hard_limit - (now-started)))[0]:
                continue
            try:
                chunk = os.read(master, 16384)
            except OSError as exc:
                if exc.errno != errno.EIO:
                    raise
                chunk = b""
            records = re.split(rb"[\r\n]", pending + chunk)
            pending = records.pop() if chunk else b""
            if discarding and records:
                records.pop(0)
                discarding = False
            if len(pending) > 65536:
                discarding = True
            if discarding:
                pending = b""
            for record in records:
                if len(record) > 65536:
                    continue
                record = csi.sub(b"", record).strip()
                match = digest_line.fullmatch(record)
                if match:
                    digest = match[1]
                    digest_count += 1
                match = layer.fullmatch(record)
                if not match:
                    continue
                layer_id, status = match.groups()
                seen.add(layer_id)
                match = progress.fullmatch(status)
                if match:
                    size = int(float(match[1]) * units[match[2]])
                    if size > uploaded.get(layer_id, 0):
                        uploaded[layer_id] = size
                        last_progress = time.monotonic()
                elif (status in (b"Pushed", b"Layer already exists")
                      or status.startswith(b"Mounted from ")):
                    if layer_id not in done:
                        done.add(layer_id)
                        last_progress = time.monotonic()
            if not chunk:
                remaining = max(0, started + hard_limit - time.monotonic())
                try:
                    rc = proc.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    print(f"FAIL: TCR_PUSH_{stage}_TIMEOUT", file=diagnostics)
                    return 1
                if rc != 0:
                    print(f"FAIL: TCR_PUSH_{stage}_CLI", file=diagnostics)
                    return 1
                if digest_count != 1:
                    print("FAIL: TCR_PUSH_DIGEST", file=diagnostics)
                    return 1
                print(digest.decode("ascii"))
                return 0
    finally:
        os.close(master)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3)

try:
    sys.exit(observe())
except Exception:
    print("FAIL: TCR_PUSH_OBSERVER", file=diagnostics)
    sys.exit(1)
