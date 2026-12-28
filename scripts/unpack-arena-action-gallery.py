from pathlib import Path
import sys
from zipfile import BadZipFile, ZIP_STORED, ZipFile

MEBIBYTE = 1024 * 1024
ROLES = "luna", "kitsune", "lilith", "nako", "queena", "stella"
POSTURE_ROLES = "kitsune", "queena", "stella"
CLIPS = {
    f"{role}-s{pose}-{variant}"
    for role in ROLES for pose in range(1, 7) for variant in range(2)
} | {
    f"{role}-p{pose}-{intensity}-{variant}"
    for role in POSTURE_ROLES for pose in range(1, 4)
    for intensity in range(1, 5) for variant in range(3)
}
EXPECTED = {f"{clip}.{ext}" for clip in CLIPS for ext in ("png", "mp4")}

archive, out = map(Path, sys.argv[1:])
try:
    if not archive.is_file() or archive.is_symlink() or archive.stat().st_size > 256 * MEBIBYTE:
        sys.exit(61)
    with ZipFile(archive) as bundle:
        entries = bundle.infolist()
        if len(entries) != len(EXPECTED) or {entry.filename for entry in entries} != EXPECTED:
            sys.exit(62)
        total = 0
        for entry in entries:
            max_file = (2 if entry.filename.endswith(".png") else 4) * MEBIBYTE
            mode = (entry.external_attr >> 16) & 0o170000
            if (entry.compress_type != ZIP_STORED or entry.flag_bits & 1
                    or mode not in (0, 0o100000) or entry.is_dir()
                    or not 0 < entry.file_size <= max_file
                    or entry.compress_size != entry.file_size):
                sys.exit(63)
            total += entry.file_size
        if total > 256 * MEBIBYTE:
            sys.exit(64)
        out.mkdir(mode=0o700)
        for entry in entries:
            with bundle.open(entry) as media, (out / entry.filename).open("xb") as target:
                data = media.read(entry.file_size + 1)
                if len(data) != entry.file_size:
                    sys.exit(65)
                target.write(data)
except (BadZipFile, OSError, ValueError, RuntimeError):
    sys.exit(66)
