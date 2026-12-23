#!/usr/bin/env python3
"""Produce and independently receive a content-addressed static site for a private release."""
import hashlib
import json
import os
import re
import stat
import sys
import zipfile
from pathlib import Path

ARCHIVE_LIMIT = 128 * 1024**2
EXPANDED_LIMIT = 512 * 1024**2
FILE_LIMIT = 10000
META = "release.json"


def require(condition):
    if not condition:
        raise ValueError("invalid web handoff")


def path_ok(name):
    return (isinstance(name, str) and len(name.encode("utf-8")) <= 512
            and all(part and part not in (".", "..") for part in name.split("/"))
            and not re.search(r"[\\:\x00-\x1f\x7f]", name)
            and not name.lower().endswith(".map"))


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def pack(root, destination, release):
    require(root.is_dir() and not root.is_symlink() and root.resolve() == root.absolute())
    inventory = {}
    total = 0
    with zipfile.ZipFile(str(destination), "x", compression=zipfile.ZIP_DEFLATED) as archive:
        for item in sorted(root.rglob("*")):
            require(not item.is_symlink())
            name = item.relative_to(root).as_posix()
            require(path_ok(name))
            if item.is_dir():
                continue
            require(item.is_file() and item.stat().st_nlink == 1)
            total += item.stat().st_size
            require(total <= EXPANDED_LIMIT and len(inventory) < FILE_LIMIT)
            contents = item.read_bytes()
            inventory[name] = digest(contents)
            archive.writestr("dist/" + name, contents)
        require("index.html" in inventory)
        metadata = encode(dict(release, files=inventory))
        require(len(metadata) <= 8 * 1024**2)
        archive.writestr(META, metadata)
    require(0 < destination.stat().st_size <= ARCHIVE_LIMIT)
    print("TARGET_DIGEST=" + digest(metadata))


def receive(root, capsule, release, expected):
    require(not root.exists() and not root.is_symlink() and root.resolve() == root.absolute())
    require(capsule.is_file() and not capsule.is_symlink() and 0 < capsule.stat().st_size <= ARCHIVE_LIMIT)
    with zipfile.ZipFile(str(capsule)) as archive:
        entries = archive.infolist()
        names = {info.filename for info in entries}
        require(1 < len(entries) == len(names) <= FILE_LIMIT + 1 and META in names)
        require(sum(entry.file_size for entry in entries) <= EXPANDED_LIMIT + 8 * 1024**2)
        require(archive.getinfo(META).file_size <= 8 * 1024**2)
        raw = archive.read(META)
        require(digest(raw) == expected)
        metadata = json.loads(raw)
        files = metadata.pop("files")
        require(metadata == release and isinstance(files, dict) and "index.html" in files)
        require(raw == encode(dict(release, files=files)))
        require(names == {"dist/" + name for name in files} | {META})
        root.mkdir(mode=0o700)
        for name, checksum in files.items():
            require(path_ok(name))
            entry = archive.getinfo("dist/" + name)
            require(stat.S_IFMT(entry.external_attr >> 16) in (0, stat.S_IFREG))
            content = archive.read(entry)
            require(digest(content) == checksum)
            output = root / name
            output.parent.mkdir(parents=True, exist_ok=True)
            with output.open("xb") as destination:
                destination.write(content)


def main(args):
    mode, directory, capsule, run, revision, baseline = args[:6]
    require(re.fullmatch(r"[1-9][0-9]{0,29}", run))
    require(all(re.fullmatch(r"[0-9a-f]{40}", value) for value in (revision, baseline)))
    require(revision != baseline)
    release = dict(version=1, service="web", run=run, revision=revision, baseline=baseline)
    os.umask(0o077)
    if mode == "pack" and len(args) == 6:
        pack(Path(directory), Path(capsule), release)
    else:
        require(mode == "receive" and len(args) == 7 and re.fullmatch(r"sha256:[0-9a-f]{64}", args[6]))
        receive(Path(directory), Path(capsule), release, args[6])


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except Exception:
        sys.exit("Web handoff rejected")
