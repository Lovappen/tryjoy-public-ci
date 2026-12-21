"""Prepare the exact Chatbot foreground handoff validated by signal rehearsal."""

import hashlib
import re
import sys
import tarfile
from pathlib import Path

LAUNCHER_SHA256 = "b6b1803c9fc625172131b60654d813d7f4f4a0769f82622a281a9790a7048297"
LAUNCHER_PATH = "/home/springboot/init.sh"


def with_exec(original):
    if hashlib.sha256(original).hexdigest() != LAUNCHER_SHA256:
        raise ValueError("Unexpected launcher checksum")
    handoffs = list(re.finditer(rb"(?m)^[ \t]*(\$LAUNCH_SCRIPT)[ \t]*\r?$", original))
    if len(handoffs) != 1:
        raise ValueError("Unexpected launcher handoff")
    handoff = handoffs[0]
    if not re.match(
        rb"\n(?:[ \t]*\r?\n)*[ \t]*return[ \t]+0;?[ \t]*(?:\r?\n|$)",
        original[handoff.end():],
    ):
        raise ValueError("Unexpected code after launcher handoff")
    position = handoff.start(1)
    return original[:position] + b"exec " + original[position:]


def build_context(archive, output, base):
    with tarfile.open(archive, "r:") as tar:
        entries = tar.getmembers()
        if len(entries) != 1:
            raise ValueError("Expected one launcher member")
        member = entries[0]
        if not member.isfile() or member.name != "init.sh" or not 0 < member.size < 65536:
            raise ValueError("Unexpected launcher member")
        with tar.extractfile(member) as source:
            corrected = with_exec(source.read())
    (output / "init.sh").write_bytes(corrected)
    (output / "Dockerfile").write_text(
        f"FROM {base}\n"
        f"COPY --chown={member.uid}:{member.gid} --chmod={member.mode:04o} init.sh {LAUNCHER_PATH}\n"
        f'CMD ["exec {LAUNCHER_PATH} start"]\n',
        encoding="utf-8",
    )


if __name__ == "__main__":
    operation, *arguments = sys.argv[1:]
    if operation == "rewrite":
        source, output = map(Path, arguments)
        output.write_bytes(with_exec(source.read_bytes()))
    elif operation == "build-context":
        archive, output, base = arguments
        build_context(Path(archive), Path(output), base)
    else:
        raise SystemExit("Unsupported launcher helper operation")
