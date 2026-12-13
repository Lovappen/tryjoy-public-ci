#!/usr/bin/env python3
"""Verify a private TCR transfer capsule or forward its verified bytes."""
import ctypes as C
import gzip
import hashlib
import hmac
import io
import json
import os
import re
import selectors
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import zipfile

HOST = "ccr.ccs.tencentyun.com"
BASE = "sha256:9755435e36208d67f4c2ffb931a36e73a41251ab21ff9da9d48d483ea9998299"
REGCTL_SHA256 = "5d29de7d03b04b50e03d7504bf57430d0d0cb434ffa126989b09960f1b0180e4"
MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"
CONFIG = "application/vnd.docker.container.image.v1+json"
LAYER = "application/vnd.docker.image.rootfs.diff.tar.gzip"
PART = r"[a-z0-9]+(?:[._-][a-z0-9]+)*"
DIGEST = r"sha256:[0-9a-f]{64}"
CAPSULE_LIMIT = 16 * 1024 ** 2
LAYER_LIMIT = 512 * 1024 ** 2
TAR_LIMIT = 1024 ** 3
WINDOW_LOG = 30
CHUNK = 1024 ** 2
REQUIRED = {"metadata.json", "manifest.json", "config.json", "patch.zst"}
META_KEYS = {"version", "run_id", "source_sha", "base_digest", "base_layer_digest",
             "seed_digest", "seed_size", "manifest_digest", "patch_digest"}


class Rejected(Exception):
    pass


def require(condition):
    if not condition:
        raise Rejected()


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def bounded_int(value, limit):
    return type(value) is int and 0 < value <= limit


def hash_bytes(value):
    return "sha256:" + hashlib.sha256(value).hexdigest()


def identity(stream, limit, copy_to=None):
    digest = hashlib.sha256()
    size = 0
    while True:
        chunk = stream.read(CHUNK)
        if not chunk:
            return "sha256:" + digest.hexdigest(), size
        size += len(chunk)
        require(size <= limit)
        digest.update(chunk)
        if copy_to is not None:
            copy_to.write(chunk)


def json_object(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result)
            result[key] = value
        return result

    def reject_constant(_value):
        raise Rejected()

    result = json.loads(raw.decode("utf-8"), object_pairs_hook=unique,
                        parse_constant=reject_constant)
    require(isinstance(result, dict))
    return result


def check_descriptor(descriptor, media_type, limit):
    require(isinstance(descriptor, dict) and set(descriptor) == {"mediaType", "digest", "size"})
    require(descriptor["mediaType"] == media_type and matches(DIGEST, descriptor["digest"]))
    require(bounded_int(descriptor["size"], limit))


def read_manifest(raw, digest):
    require(hash_bytes(raw) == digest)
    obj = json_object(raw)
    require(set(obj) == {"schemaVersion", "mediaType", "config", "layers"})
    require(type(obj["schemaVersion"]) is int and obj["schemaVersion"] == 2)
    require(obj["mediaType"] == MANIFEST)
    check_descriptor(obj["config"], CONFIG, CAPSULE_LIMIT)
    layers = obj["layers"]
    require(isinstance(layers, list) and 0 < len(layers) <= 128)
    seen = {}
    for layer in layers:
        check_descriptor(layer, LAYER, LAYER_LIMIT)
        require(seen.setdefault(layer["digest"], layer["size"]) == layer["size"])
    return obj["config"], layers


def config_diff_ids(raw, descriptor, layers):
    require(len(raw) == descriptor["size"] and hash_bytes(raw) == descriptor["digest"])
    obj = json_object(raw)
    require(obj.get("os") == "linux" and obj.get("architecture") == "amd64")
    rootfs = obj.get("rootfs")
    require(isinstance(rootfs, dict) and rootfs.get("type") == "layers")
    diff_ids = rootfs.get("diff_ids")
    require(isinstance(diff_ids, list) and len(diff_ids) == len(layers))
    require(all(matches(DIGEST, digest) for digest in diff_ids))
    return diff_ids


def unpack(raw):
    result = {}
    total = 0
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        members = archive.infolist()
        require(4 <= len(members) <= 131 and not archive.comment)
        for member in members:
            name = member.filename
            require(name == member.orig_filename and name not in result)
            require(name in REQUIRED or matches(r"blobs/[0-9a-f]{64}", name))
            require(member.compress_type == zipfile.ZIP_STORED)
            require(not (member.flag_bits & 1) and member.compress_size == member.file_size)
            require(bounded_int(member.file_size, CAPSULE_LIMIT))
            total += member.file_size
            require(total <= CAPSULE_LIMIT)
            result[name] = archive.read(member)
            require(len(result[name]) == member.file_size)
    require(REQUIRED <= set(result))
    return result


def command(argv, limit, source=None, destination=None, missing_prefix=None, env=None):
    """Keep subprocess output bounded and private, including error output."""
    output = io.BytesIO() if destination is None else destination
    errors = bytearray()
    received = 0
    deadline = time.monotonic() + 300
    with subprocess.Popen(argv, env=env,
                          stdin=source if source is not None else subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        try:
            with selectors.DefaultSelector() as ready:
                ready.register(process.stdout, selectors.EVENT_READ)
                ready.register(process.stderr, selectors.EVENT_READ)
                while ready.get_map():
                    remaining = deadline - time.monotonic()
                    require(remaining > 0)
                    for key, _event in ready.select(remaining):
                        chunk = os.read(key.fd, CHUNK)
                        if not chunk:
                            ready.unregister(key.fileobj)
                        elif key.fileobj is process.stderr:
                            require(len(errors) + len(chunk) <= 16384)
                            errors.extend(chunk)
                        else:
                            received += len(chunk)
                            require(received <= limit)
                            output.write(chunk)
            status = process.wait(timeout=max(0, deadline - time.monotonic()))
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
    if status != 0:
        if missing_prefix is not None and received == 0 and not_found(errors, missing_prefix):
            return None
        raise Rejected()
    require(not errors)
    return output.getvalue() if destination is None else received


class Registry:
    def __init__(self, repo, config_path):
        self.repo = repo
        self.env = dict(os.environ, REGCTL_CONFIG=config_path)
        self.client = shutil.which("regctl")
        require(self.client and os.path.isabs(self.client))
        with open(self.client, "rb") as binary:
            digest, _size = identity(binary, 128 * CHUNK)
        require(digest == "sha256:" + REGCTL_SHA256)

    def call(self, args, limit=4096, **kwargs):
        return command([self.client] + args, limit, env=self.env, **kwargs)

    def get_blob(self, digest, limit, destination=None):
        return self.call(["blob", "get", self.repo, digest], limit, destination=destination)

    def get_manifest(self, digest):
        return self.call(["manifest", "get", self.repo + "@" + digest, "--format", "raw-body"],
                         CAPSULE_LIMIT)

    def blob_exists(self, descriptor):
        digest = descriptor["digest"]
        prefix = "failed to request blob head, digest {}, ref {}:latest: ".format(digest, self.repo)
        value = self.call(["blob", "head", self.repo, digest, "--format",
                           '{{index .RawHeaders "Docker-Content-Digest" 0}} '
                           '{{index .RawHeaders "Content-Length" 0}}'],
                          missing_prefix=prefix)
        if value is None:
            return False
        expected = "{} {}".format(digest, descriptor["size"]).encode("ascii")
        require(value.strip() == expected)
        return True

    def tag_digest(self, tag):
        ref = self.repo + ":" + tag
        prefix = "failed to request manifest head {}: ".format(ref)
        value = self.call(["manifest", "head", ref, "--require-digest"], missing_prefix=prefix)
        if value is None:
            return None
        value = value.strip().decode("ascii")
        require(matches(DIGEST, value))
        return value

    def put_blob(self, descriptor, source):
        digest = descriptor["digest"]
        value = self.call(["blob", "put", self.repo, "--digest", digest], source=source)
        require(value.strip() == digest.encode("ascii") and self.blob_exists(descriptor))

    def put_manifest(self, tag, source, digest):
        value = self.call(["manifest", "put", self.repo + ":" + tag, "--content-type", MANIFEST,
                           "--format", "{{.Manifest.GetDescriptor.Digest}}"],
                          source=source)
        require(value.strip() == digest.encode("ascii"))


def not_found(stderr, prefix):
    # The pinned client wraps HTTP failures with the request reference and status.
    expected = (prefix + "request failed: not found [http 404]:").encode("ascii")
    error = bytes(stderr).strip()
    if not error.startswith(expected):
        return False
    body = error[len(expected):].strip()
    if not body:  # HEAD responses generally have no body.
        return True
    errors = json_object(body).get("errors")
    code = "BLOB_UNKNOWN" if prefix.startswith("failed to request blob head,") else "MANIFEST_UNKNOWN"
    return (isinstance(errors, list) and len(errors) == 1 and isinstance(errors[0], dict)
            and errors[0].get("code") == code)


class InputBuffer(C.Structure):
    _fields_ = [("src", C.c_void_p), ("size", C.c_size_t), ("pos", C.c_size_t)]


class OutputBuffer(C.Structure):
    _fields_ = [("dst", C.c_void_p), ("size", C.c_size_t), ("pos", C.c_size_t)]


def restore(seed, patch, target, descriptor):
    lib = C.CDLL("libzstd.so.1")

    def bind(name, result, *args):
        method = getattr(lib, name)
        method.restype = result
        method.argtypes = args
        return method

    create = bind("ZSTD_createDCtx", C.c_void_p)
    free = bind("ZSTD_freeDCtx", C.c_size_t, C.c_void_p)
    is_error = bind("ZSTD_isError", C.c_uint, C.c_size_t)
    parameter = bind("ZSTD_DCtx_setParameter", C.c_size_t, C.c_void_p, C.c_int, C.c_int)
    prefix = bind("ZSTD_DCtx_refPrefix", C.c_size_t, C.c_void_p, C.c_char_p, C.c_size_t)
    decode = bind("ZSTD_decompressStream", C.c_size_t, C.c_void_p,
                  C.POINTER(OutputBuffer), C.POINTER(InputBuffer))

    context = create()
    require(context)
    digest = hashlib.sha256()
    written = 0
    patch_pointer = C.c_char_p(patch)
    read = InputBuffer(C.cast(patch_pointer, C.c_void_p), len(patch), 0)
    chunk = C.create_string_buffer(CHUNK)
    try:
        require(not is_error(parameter(context, 100, WINDOW_LOG)))  # ZSTD_d_windowLogMax
        # The default prefix content type is raw bytes, as used by --patch-from.
        require(not is_error(prefix(context, seed, len(seed))))
        while True:
            before = read.pos
            output = OutputBuffer(C.addressof(chunk), len(chunk), 0)
            remaining = decode(context, C.byref(output), C.byref(read))
            require(not is_error(remaining))
            written += output.pos
            require(written <= descriptor["size"])
            data = chunk[:output.pos]
            digest.update(data)
            target.write(data)
            if remaining == 0:
                require(read.pos == read.size)
                break
            require(read.pos != before or output.pos > 0)
    finally:
        free(context)
    require(written == descriptor["size"] and "sha256:" + digest.hexdigest() == descriptor["digest"])


def layer_diff_id(stream, expected, output=None):
    with gzip.GzipFile(fileobj=stream, mode="rb") as unpacked:
        digest, size = identity(unpacked, TAR_LIMIT, output)
    require(size > 0 and digest == expected)


def execution_context(mode, run_id):
    if mode == "--verify-only":
        require(os.environ.get("GITHUB_ACTIONS") == "true")
        require(os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted")
        require(os.environ.get("GITHUB_REPOSITORY", "").lower() == "lovappen/tryjoy-public-ci")
        require(os.environ.get("GITHUB_RUN_ID") == run_id)
    else:
        require(os.environ.get("GITHUB_ACTIONS") != "true")
        expected = os.environ.get("TRANSFER_EXPECTED_HOST_SHA256")
        require(matches(r"[0-9a-f]{64}", expected))
        hostname = socket.gethostname().lower()
        require(hostname)
        actual = hashlib.sha256(hostname.encode("utf-8")).hexdigest()
        require(hmac.compare_digest(actual, expected))


def run(stage, args, config_path):
    require(len(args) == 6)
    mode, repo, run_id, source_sha, capsule_digest, target_digest = args
    require(mode in ("--verify-only", "--forward"))
    require(matches(re.escape(HOST) + "/" + PART + "/" + PART, repo) and len(repo) <= 255)
    require(matches(r"[0-9]{1,30}", run_id) and matches(r"[0-9a-f]{40}", source_sha))
    require(matches(DIGEST, capsule_digest) and matches(DIGEST, target_digest))
    tag = "test-{}-{}".format(source_sha, run_id)
    stage("CONTEXT")
    execution_context(mode, run_id)
    registry = Registry(repo, config_path)

    stage("CAPSULE")
    capsule = registry.get_blob(capsule_digest, CAPSULE_LIMIT)
    require(hash_bytes(capsule) == capsule_digest)
    parts = unpack(capsule)
    metadata = json_object(parts["metadata.json"])
    require(set(metadata) == META_KEYS)
    require(type(metadata["version"]) is int and metadata["version"] == 1)
    require(metadata["run_id"] == run_id and metadata["source_sha"] == source_sha)
    require(metadata["base_digest"] == BASE and metadata["manifest_digest"] == target_digest)
    require(matches(DIGEST, metadata["seed_digest"]) and bounded_int(metadata["seed_size"], LAYER_LIMIT))
    require(hash_bytes(parts["patch.zst"]) == metadata["patch_digest"])
    manifest = parts["manifest.json"]
    config = parts["config.json"]
    target_config, layers = read_manifest(manifest, target_digest)
    diff_ids = config_diff_ids(config, target_config, layers)

    stage("BASELINE")
    base_config, base_layers = read_manifest(registry.get_manifest(BASE), BASE)
    base_diff_ids = config_diff_ids(registry.get_blob(base_config["digest"], base_config["size"]),
                                   base_config, base_layers)
    base_last = base_layers[-1]
    require(metadata["base_layer_digest"] == base_last["digest"])
    parents = {}
    for diff_id, descriptor in zip(base_diff_ids[:-1], base_layers[:-1]):
        parents.setdefault(diff_id, set()).add((descriptor["digest"], descriptor["size"]))

    stage("PARENTS")
    used = set()
    checked = set()
    payloads = {}
    add_payload(payloads, target_config, config)
    for layer, diff_id in zip(layers[:-1], diff_ids[:-1]):
        digest = layer["digest"]
        key = (digest, layer["size"])
        if diff_id in parents:
            require(key in parents[diff_id])
            if key not in checked:
                require(registry.blob_exists(layer))
                checked.add(key)
            continue
        name = "blobs/" + digest[7:]
        require(name in parts)
        data = parts[name]
        require(len(data) == layer["size"] and hash_bytes(data) == digest)
        layer_diff_id(io.BytesIO(data), diff_id)
        used.add(name)
        add_payload(payloads, layer, data)
    require(set(parts) == REQUIRED | used)

    with tempfile.TemporaryFile() as seed_file, tempfile.TemporaryFile() as target:
        stage("SEED")
        with tempfile.TemporaryFile() as old_layer, tempfile.TemporaryFile() as tar:
            require(registry.get_blob(base_last["digest"], base_last["size"],
                                      destination=old_layer) == base_last["size"])
            old_layer.seek(0)
            require(identity(old_layer, base_last["size"]) == (base_last["digest"], base_last["size"]))
            old_layer.seek(0)
            layer_diff_id(old_layer, base_diff_ids[-1], tar)
            tar.seek(0)
            require(not os.environ.get("GZIP"))
            require(command(["gzip", "--rsyncable", "-n", "-1", "-c"], metadata["seed_size"],
                            source=tar, destination=seed_file) == metadata["seed_size"])
        seed_file.seek(0)
        seed = seed_file.read(metadata["seed_size"])
        require(len(seed) == metadata["seed_size"] and hash_bytes(seed) == metadata["seed_digest"])

        stage("RESTORE")
        target_last = layers[-1]
        restore(seed, parts["patch.zst"], target, target_last)
        del seed
        target.seek(0)
        layer_diff_id(target, diff_ids[-1])

        if mode == "--verify-only":
            stage("REGISTRY_PREFLIGHT")
            current = registry.tag_digest(tag)
            require(current is None or current == target_digest)
            registry.blob_exists(target_last)
        else:
            stage("FORWARD")
            forward(registry, tag, target_digest, manifest, payloads, target_last, target)

    print("TRANSFER_OK mode={} run_id={} source_sha={} target_digest={}".format(
        mode[2:], run_id, source_sha, target_digest), flush=True)


def add_payload(payloads, descriptor, data):
    key = descriptor["digest"]
    require(payloads.setdefault(key, (descriptor, data)) == (descriptor, data))


def forward(registry, tag, digest, manifest, payloads, last, target):
    current = registry.tag_digest(tag)
    require(current is None or current == digest)
    require(last["digest"] not in payloads or payloads[last["digest"]][0] == last)

    # Resolve all reads before making the first write.
    missing = [(desc, data) for desc, data in payloads.values() if not registry.blob_exists(desc)]
    last_missing = last["digest"] not in payloads and not registry.blob_exists(last)
    require(current is None or (not missing and not last_missing))
    for desc, data in missing:
        with tempfile.TemporaryFile() as source:
            source.write(data)
            source.seek(0)
            registry.put_blob(desc, source)
    if last_missing:
        target.seek(0)
        registry.put_blob(last, target)

    current = registry.tag_digest(tag)
    require(current is None or current == digest)
    if current is None:
        with tempfile.TemporaryFile() as source:
            source.write(manifest)
            source.seek(0)
            registry.put_manifest(tag, source, digest)
    require(registry.tag_digest(tag) == digest)


def main():
    current = ["ARGUMENTS"]

    def stage(name):
        current[0] = name

    try:
        with tempfile.TemporaryDirectory() as work:
            # Use Docker's existing authorization without regctl host/mirror overrides.
            config_path = os.path.join(work, "regctl.json")
            with open(config_path, "w", encoding="ascii") as config:
                config.write("{}")
            run(stage, sys.argv[1:], config_path)
    except (Exception, KeyboardInterrupt):
        print("TRANSFER_FAILED stage=" + current[0], flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
