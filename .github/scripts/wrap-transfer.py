"""Wrap a private image capsule as a single Docker manifest layer."""

import gzip
import hashlib
import json
import shutil
import sys
import tarfile
from pathlib import Path

def digest(path):
    with path.open("rb") as stream:
        return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()

def descriptor(path, media_type):
    return {"mediaType": media_type, "size": path.stat().st_size, "digest": digest(path)}

def write_json(path, value):
    path.write_bytes(json.dumps(value, separators=(",", ":")).encode("ascii"))

capsule = Path("handoff.zip")
raw_layer = Path("relay-layer.tar")
layer = Path("relay-layer.tar.gz")
config = Path("relay-config.json")
member = tarfile.TarInfo("handoff.zip")
member.size = capsule.stat().st_size
member.mode = 0o644
with tarfile.open(raw_layer, "x", format=tarfile.USTAR_FORMAT) as archive, capsule.open("rb") as source:
    archive.addfile(member, source)
with raw_layer.open("rb") as source, layer.open("xb") as output:
    with gzip.GzipFile(filename="", mode="wb", fileobj=output, mtime=0) as compressed:
        shutil.copyfileobj(source, compressed)
write_json(config, {
    "architecture": "amd64", "os": "linux", "config": {},
    "rootfs": {"type": "layers", "diff_ids": [digest(raw_layer)]},
})
raw_layer.unlink()
write_json(Path("relay-manifest.json"), {
    "schemaVersion": 2, "mediaType": sys.argv[1],
    "config": descriptor(config, "application/vnd.docker.container.image.v1+json"),
    "layers": [descriptor(layer, "application/vnd.docker.image.rootfs.diff.tar.gzip")],
})
