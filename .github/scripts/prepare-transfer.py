#!/usr/bin/env python3
"""Prepare an offline, verified transfer capsule from two Docker image saves."""

import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from contextlib import nullcontext
from pathlib import Path, PurePosixPath

BASE_DIGEST = "sha256:9755435e36208d67f4c2ffb931a36e73a41251ab21ff9da9d48d483ea9998299"
MANIFEST_TYPE = "application/vnd.docker.distribution.manifest.v2+json"
CONFIG_TYPE = "application/vnd.docker.container.image.v1+json"
LAYER_TYPE = "application/vnd.docker.image.rootfs.diff.tar.gzip"
LIMIT = 16 * 1024**2
BLOCK = 1024**2
MISSION_REV90_BASE = "sha256:4dad97a81a286fee3087d8ed51e9a023d83d42ad2a4690bcc1c7ca9578cb9f92"
MISSION_REV90_SOURCE = "fc81045a2af018f69d6817b1b84b88f8cf271c28"


def require(condition):
    if not condition:
        raise ValueError("transfer contract violation")


def digest_bytes(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def file_identity(path):
    with path.open("rb") as stream:
        return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest(), path.stat().st_size


def check_descriptor(descriptor, media_type):
    require(descriptor["mediaType"] == media_type and "urls" not in descriptor)
    require(re.fullmatch(r"sha256:[0-9a-f]{64}", descriptor["digest"]))
    require(type(descriptor["size"]) is int and descriptor["size"] > 0)


def member(archive, name):
    path = PurePosixPath(name)
    require(not path.is_absolute() and ".." not in path.parts and path.parts)
    entry, = (entry for entry in archive.getmembers() if PurePosixPath(entry.name) == path)
    require(entry.isfile())
    return archive.extractfile(entry)


def read_member(archive, name):
    with member(archive, name) as stream:
        data = stream.read(LIMIT + 1)
    require(len(data) <= LIMIT)
    return data


def verified_layer(archive, name, expected, output):
    digest = hashlib.sha256()
    with member(archive, name) as raw:
        source = gzip.GzipFile(fileobj=raw) if raw.peek(2).startswith(b"\x1f\x8b") else nullcontext(raw)
        with source as stream, (output.open("xb") if output else nullcontext()) as target:
            while chunk := stream.read(BLOCK):
                digest.update(chunk)
                if target is not None:
                    target.write(chunk)
    require("sha256:" + digest.hexdigest() == expected)


def open_image(archive):
    image, = json.loads(read_member(archive, "manifest.json"))
    config_bytes = read_member(archive, image["Config"])
    config = json.loads(config_bytes)
    require(config["os"] == "linux" and config["architecture"] == "amd64")
    require(config["rootfs"]["type"] == "layers")
    layers = image["Layers"]
    diff_ids = config["rootfs"]["diff_ids"]
    require(isinstance(layers, list) and isinstance(diff_ids, list) and len(layers) == len(diff_ids) > 0)
    require(all(re.fullmatch(r"sha256:[0-9a-f]{64}", digest) for digest in diff_ids))
    return config_bytes, layers, diff_ids


def same_bytes(left, right):
    while True:
        chunk = left.read(BLOCK)
        if chunk != right.read(BLOCK):
            return False
        if not chunk:
            return True


def verify_jar(layer_path, app_jar):
    if app_jar:
        jar = Path(app_jar)
        service = "tryfun-app"
    else:
        jar, = Path("image-context").glob("tryfun-chatbot-server-*.jar")
        service = "tryfun-chatbot-server"
    require(jar.is_file() and not jar.is_symlink())
    directory = PurePosixPath("home/webapps") / service
    with tarfile.open(layer_path, "r:") as layer:
        entry, = (entry for entry in layer
                  if (path := PurePosixPath(entry.name)).parent == directory
                  and re.fullmatch(re.escape(service) + r"-.+\.jar", path.name))
        if app_jar:
            require(all(item.isfile() and item.name == entry.name or
                        item.isdir() and PurePosixPath(item.name) in directory.parents
                        or item.isdir() and PurePosixPath(item.name) == directory
                        for item in layer.getmembers()))
        require(entry.isfile() and (app_jar or PurePosixPath(entry.name).name == jar.name))
        with layer.extractfile(entry) as extracted, jar.open("rb") as packaged:
            require(same_bytes(extracted, packaged))


def run(*args, stdout=subprocess.DEVNULL):
    subprocess.run(args, stdin=subprocess.DEVNULL, stdout=stdout, stderr=subprocess.DEVNULL,
                   check=True, timeout=300)


def compress(source, destination):
    with destination.open("xb") as output:
        run("gzip", "--rsyncable", "-n", "-1", "-c", source, stdout=output)


def json_bytes(obj):
    return json.dumps(obj, separators=(",", ":"), sort_keys=True).encode("ascii")


def delta(seed, target, patch, restored, reserved_bytes=0):
    layer_digest, layer_size = file_identity(target)
    run("zstd", "-q", "-T1", "--memory=1GB", f"--patch-from={seed}", target, "-o", patch)
    patch_digest, patch_size = file_identity(patch)
    require(reserved_bytes + patch_size < LIMIT)
    run("zstd", "-q", "-d", "--memory=1GB", f"--patch-from={seed}", patch, "-o", restored)
    require(file_identity(restored) == (layer_digest, layer_size))
    with target.open("rb") as expected, restored.open("rb") as actual:
        require(same_bytes(expected, actual))

    return layer_size, patch_digest, patch_size


def prepare_overlay(args):
    """Package an already verified single-layer overlay from the hosted runner."""
    base_digest, run_id, source_sha = args
    require(re.fullmatch(r"sha256:[0-9a-f]{64}", base_digest))
    require(re.fullmatch(r"[1-9][0-9]*", run_id) and len(run_id) <= 32)
    require(re.fullmatch(r"[0-9a-f]{40}", source_sha))
    base_bytes = Path("base-manifest.json").read_bytes()
    require(len(base_bytes) <= LIMIT and digest_bytes(base_bytes) == base_digest)
    base = json.loads(base_bytes)
    manifest = json.loads(Path("manifest.json").read_bytes())
    config = Path("config.json").read_bytes()
    require(base["schemaVersion"] == 2 and base["mediaType"] == MANIFEST_TYPE)
    require(manifest["schemaVersion"] == 2 and manifest["mediaType"] == MANIFEST_TYPE)
    require(manifest["layers"][:-1] == base["layers"])
    check_descriptor(base["config"], CONFIG_TYPE)
    check_descriptor(manifest["config"], CONFIG_TYPE)
    seed_index = -1
    if base_digest == MISSION_REV90_BASE and source_sha == MISSION_REV90_SOURCE:
        # This image adds a small launcher layer after the application JAR.
        require(len(base["layers"]) == 13)
        require(base["layers"][-2]["size"] == 274649364 and base["layers"][-1]["size"] == 1573)
        seed_index = -2
        check_descriptor(base["layers"][seed_index], LAYER_TYPE)
    require(digest_bytes(config) == manifest["config"]["digest"] and len(config) == manifest["config"]["size"])
    with tempfile.TemporaryDirectory(prefix=".transfer-", dir=".") as tmp:
        work = Path(tmp)
        raw = work / "base.tar"
        seed = work / "seed.gz"
        target = work / "target.gz"
        patch = work / "patch.zst"
        restored = work / "restored.gz"
        with tarfile.open("base-image.tar", "r:") as archive:
            base_config, layers, base_diff_ids = open_image(archive)
            require(digest_bytes(base_config) == base["config"]["digest"]
                    and len(base_config) == base["config"]["size"] and len(layers) == len(base["layers"]))
            verified_layer(archive, layers[seed_index], base_diff_ids[seed_index], raw)
        config_object = json.loads(config)
        require(config_object["rootfs"]["diff_ids"][:-1] == base_diff_ids)
        overlay = Path("layer.tar")
        require(file_identity(overlay)[0] == config_object["rootfs"]["diff_ids"][-1])
        compress(raw, seed)
        raw.unlink()
        compress(overlay, target)
        layer_digest, layer_size = file_identity(target)
        manifest["layers"][-1] = {"mediaType": LAYER_TYPE, "digest": layer_digest, "size": layer_size}
        manifest_bytes = json_bytes(manifest)
        manifest_digest = digest_bytes(manifest_bytes)
        seed_digest, seed_size = file_identity(seed)
        layer_size, patch_digest, patch_size = delta(seed, target, patch, restored)
        metadata = json_bytes({
            "version": 1, "run_id": run_id, "source_sha": source_sha, "base_digest": base_digest,
            "base_layer_digest": base["layers"][seed_index]["digest"], "seed_digest": seed_digest,
            "seed_size": seed_size, "manifest_digest": manifest_digest, "patch_digest": patch_digest,
        })
        capsule = work / "capsule.zip"
        with zipfile.ZipFile(capsule, "x", compression=zipfile.ZIP_STORED, allowZip64=False) as archive:
            archive.writestr("metadata.json", metadata)
            archive.writestr("manifest.json", manifest_bytes)
            archive.writestr("config.json", config)
            archive.write(patch, "patch.zst")
        capsule_size = capsule.stat().st_size
        require(capsule_size <= LIMIT)
        os.link(capsule, "handoff.zip")
    print(f"TRANSFER_READY capsule_bytes={capsule_size} layer_bytes={layer_size} patch_bytes={patch_size}")
    print(f"TARGET_DIGEST={manifest_digest}")


def prepare(args):
    stage = "INPUT"
    try:
        app_jar = None
        base_digest = BASE_DIGEST
        if args[:1] == ["--app-base"]:
            _, base_digest, app_jar = args[:3]
            require(re.fullmatch(r"sha256:[0-9a-f]{64}", base_digest))
            args = args[3:]
        baseline_path, candidate_path, base_manifest_path, run_id, source_sha, output_path = args
        require(re.fullmatch(r"[1-9][0-9]*", run_id) and len(run_id) <= 32)
        require(re.fullmatch(r"[0-9a-f]{40}", source_sha))
        output = Path(output_path)
        require(not output.exists() and not output.is_symlink())
        with Path(base_manifest_path).open("rb") as stream:
            base_bytes = stream.read(LIMIT + 1)
        require(len(base_bytes) <= LIMIT and digest_bytes(base_bytes) == base_digest)
        base = json.loads(base_bytes)
        require(base["schemaVersion"] == 2 and base["mediaType"] == MANIFEST_TYPE)
        check_descriptor(base["config"], CONFIG_TYPE)
        for descriptor in base["layers"]:
            check_descriptor(descriptor, LAYER_TYPE)

        with tempfile.TemporaryDirectory(prefix=".transfer-", dir=output.parent) as tmp:
            work = Path(tmp)
            raw = work / "layer.tar"
            seed = work / "seed.gz"
            target = work / "target.gz"
            patch = work / "patch.zst"
            restored = work / "restored.gz"
            stage = "BASE_IMAGE"
            with tarfile.open(baseline_path, "r:*") as archive:
                config, layers, base_diff_ids = open_image(archive)
                require(digest_bytes(config) == base["config"]["digest"] and len(config) == base["config"]["size"])
                require(len(layers) == len(base["layers"]))
                for index, (name, diff_id) in enumerate(zip(layers, base_diff_ids)):
                    verified_layer(archive, name, diff_id, raw if index == len(layers) - 1 else None)
            parents = dict(zip(base_diff_ids[:-1], base["layers"][:-1]))
            if app_jar:
                parents = dict(zip(base_diff_ids, base["layers"]))
            stage = "SEED"
            compress(raw, seed)
            raw.unlink()
            seed_digest, seed_size = file_identity(seed)

            stage = "CANDIDATE_IMAGE"
            descriptors = []
            new_blobs = {}
            extra_size = 0
            with tarfile.open(candidate_path, "r:*") as archive:
                config, layers, diff_ids = open_image(archive)
                if app_jar:
                    require(diff_ids[:-1] == base_diff_ids)
                for index, (name, diff_id) in enumerate(zip(layers, diff_ids)):
                    last = index == len(layers) - 1
                    existing = None if last else parents.get(diff_id)
                    verified_layer(archive, name, diff_id, None if existing else raw)
                    if existing:
                        descriptors.append(existing)
                        continue
                    stage = "TARGET_JAR" if last else "EXTRA_LAYER"
                    if last:
                        verify_jar(raw, app_jar)
                    blob = target if last else work / f"extra-{index}.gz"
                    compress(raw, blob)
                    raw.unlink()
                    digest, size = file_identity(blob)
                    descriptors.append({"mediaType": LAYER_TYPE, "digest": digest, "size": size})
                    if not last and digest not in new_blobs:
                        extra_size += size
                        require(extra_size < LIMIT)
                        new_blobs[digest] = blob
                    elif not last:
                        blob.unlink()
                    stage = "CANDIDATE_IMAGE"

            stage = "PATCH"
            layer_size, patch_digest, patch_size = delta(seed, target, patch, restored, extra_size)

            stage = "CAPSULE"
            manifest = json_bytes({
                "schemaVersion": 2, "mediaType": MANIFEST_TYPE,
                "config": {"mediaType": CONFIG_TYPE, "digest": digest_bytes(config), "size": len(config)},
                "layers": descriptors,
            })
            manifest_digest = digest_bytes(manifest)
            metadata = json_bytes({
                "version": 1, "run_id": run_id, "source_sha": source_sha, "base_digest": base_digest,
                "base_layer_digest": base["layers"][-1]["digest"], "seed_digest": seed_digest,
                "seed_size": seed_size, "manifest_digest": manifest_digest, "patch_digest": patch_digest,
            })
            capsule = work / "capsule.zip"
            with zipfile.ZipFile(capsule, "x", compression=zipfile.ZIP_STORED, allowZip64=False) as archive:
                archive.writestr("metadata.json", metadata)
                archive.writestr("manifest.json", manifest)
                archive.writestr("config.json", config)
                archive.write(patch, "patch.zst")
                for digest, blob in sorted(new_blobs.items()):
                    archive.write(blob, "blobs/" + digest.removeprefix("sha256:"))
            capsule_size = capsule.stat().st_size
            require(capsule_size <= LIMIT)
            os.link(capsule, output)

        print(f"TRANSFER_READY capsule_bytes={capsule_size} layer_bytes={layer_size} patch_bytes={patch_size}")
        print(f"TARGET_DIGEST={manifest_digest}")
        return 0
    except Exception:
        print(f"FAIL: TRANSFER_{stage}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:2] == ["--verified-overlay"]:
        try:
            prepare_overlay(sys.argv[2:])
        except Exception:
            print("FAIL: TRANSFER_OVERLAY", file=sys.stderr)
            sys.exit(1)
    else:
        sys.exit(prepare(sys.argv[1:]))
