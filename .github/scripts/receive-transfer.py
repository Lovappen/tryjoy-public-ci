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
import tarfile
import tempfile
import time
import zipfile

HOST = "ccr.ccs.tencentyun.com"
MISSION_REV90_BASE = "sha256:4dad97a81a286fee3087d8ed51e9a023d83d42ad2a4690bcc1c7ca9578cb9f92"
MISSION_REV90_SOURCE = "c8c9b83a500ecd979255208397d15594eaa46369"
VERIFIED_SERVICE_BASE_HASHES = {
    "meta-app": (
        "af988eef8358cfdf45a7d0df4ef92960072f20617dcaa187b7e1413435245178",
        "1c0ee2424d12c135b26bb0347f512ac182af2203a38c097343a5df1a61369817",
    ),
    "meta-game": ("0b111ab01611fafa5d89944307e7661321dbe73c13ab63c7a35e27a6e3c68b48",),
    "meta-admin": (
        "93f976f92352ac9626292df084df4e9e127701cfc3f58013fa73fb57af80c840",
        "2cd8306c3f5dfcef0b0b3c4e12c1a25ef22f46661f8ae7ce53a9f6bb9055fd82",
    ),
}
PROD_CANDIDATE_BASE_HASHES = {
    "meta-app": ("2ef144e5a2618c55719d0601733b68f3d6fd75d798191203799aca6fb97104a4",),
    "meta-game": ("4381f26afe086e44d2fcba23093e3e98f409a9fec099f2ef44c0269e8544faec",),
    "meta-activity": ("60b40807192015f71ab4bd4d5334f5b723446fdcd4561793b0867eaaee9bcf9f",),
    "meta-chatbot": (
        "7464e6c588fdd557c94bc3b3cceaa9ead6383500fd2f64f2784296a883b1547a",
        # Reviewed revision 87 artifact from production build 50737311327.
        "2df4ae0897b1d2115b5ffcb4cc102733bcde492f88e759a812215a1818089890",
    ),
    "meta-admin": ("0fab5e879f77c1ba65604d08fcc1731697aee13b5a3807ec7c864ff1be880121",),
}
BASE = "sha256:9755435e36208d67f4c2ffb931a36e73a41251ab21ff9da9d48d483ea9998299"
REGCTL_SHA256 = "5d29de7d03b04b50e03d7504bf57430d0d0cb434ffa126989b09960f1b0180e4"
MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"
CONFIG = "application/vnd.docker.container.image.v1+json"
LAYER = "application/vnd.docker.image.rootfs.diff.tar.gzip"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
OCI_CONFIG = "application/vnd.oci.image.config.v1+json"
OCI_LAYER = "application/vnd.oci.image.layer.v1.tar+gzip"
PART = r"[a-z0-9]+(?:[._-][a-z0-9]+)*"
DIGEST = r"sha256:[0-9a-f]{64}"
CAPSULE_LIMIT = 16 * 1024 ** 2
TRANSPORT_DOC_LIMIT = 64 * 1024
TRANSPORT_LAYER_LIMIT = CAPSULE_LIMIT + 128 * 1024
TRANSPORT_TAR_LIMIT = CAPSULE_LIMIT + 64 * 1024
DOCKER_BASE_SAVE_LIMIT = 4 * 1024 ** 3
DOCKER_TRANSPORT_SAVE_LIMIT = TRANSPORT_LAYER_LIMIT + 1024 ** 2
LAYER_LIMIT = 512 * 1024 ** 2
TAR_LIMIT = 1024 ** 3
WINDOW_LOG = 30
CHUNK = 1024 ** 2
REQUIRED = {"metadata.json", "manifest.json", "config.json", "patch.zst"}
META_KEYS = {"version", "run_id", "source_sha", "base_digest", "base_layer_digest",
             "seed_digest", "seed_size", "manifest_digest", "patch_digest"}


class Rejected(Exception):
    def __init__(self, code="INVALID"):
        self.code = code


def require(condition, code="INVALID"):
    if not condition:
        raise Rejected(code)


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


def json_value(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result)
            result[key] = value
        return result

    def reject_constant(_value):
        raise Rejected()

    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique,
                      parse_constant=reject_constant)


def json_object(raw):
    result = json_value(raw)
    require(isinstance(result, dict))
    return result


def check_descriptor(descriptor, media_type, limit):
    require(isinstance(descriptor, dict) and set(descriptor) == {"mediaType", "digest", "size"})
    require(descriptor["mediaType"] == media_type and matches(DIGEST, descriptor["digest"]))
    require(bounded_int(descriptor["size"], limit))


def read_manifest(raw, digest, transport=False):
    require(hash_bytes(raw) == digest, "DIGEST_MISMATCH")
    obj = json_object(raw)
    require(set(obj) == {"schemaVersion", "mediaType", "config", "layers"})
    require(type(obj["schemaVersion"]) is int and obj["schemaVersion"] == 2)
    media_type = obj["mediaType"]
    require(media_type == MANIFEST or (transport and media_type == OCI_MANIFEST))
    config_type, layer_type = (OCI_CONFIG, OCI_LAYER) if media_type == OCI_MANIFEST else (CONFIG, LAYER)
    check_descriptor(obj["config"], config_type, TRANSPORT_DOC_LIMIT if transport else CAPSULE_LIMIT)
    layers = obj["layers"]
    require(isinstance(layers, list) and 0 < len(layers) <= 128)
    require(not transport or len(layers) == 1)
    seen = {}
    for layer in layers:
        check_descriptor(layer, layer_type, TRANSPORT_LAYER_LIMIT if transport else LAYER_LIMIT)
        require(seen.setdefault(layer["digest"], layer["size"]) == layer["size"])
    return obj["config"], layers


def config_diff_ids(raw, descriptor, layers, transport=False):
    require(len(raw) == descriptor["size"], "SIZE_MISMATCH")
    require(hash_bytes(raw) == descriptor["digest"], "DIGEST_MISMATCH")
    obj = json_object(raw)
    require(obj.get("os") == "linux" and obj.get("architecture") == "amd64")
    if transport:
        runtime = obj.get("config")
        require(isinstance(runtime, dict))
        require(all(runtime.get(key) in (None, []) for key in ("Entrypoint", "Cmd", "OnBuild")))
        require(runtime.get("Healthcheck") in (None, {"Test": ["NONE"]}))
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


def command(argv, limit, source=None, destination=None, missing_prefix=None, env=None,
            timeout=300, transport_retry=False):
    """Keep subprocess output bounded and private, including error output."""
    output = io.BytesIO() if destination is None else destination
    errors = bytearray()
    received = 0
    deadline = time.monotonic() + timeout
    with subprocess.Popen(argv, env=env,
                          stdin=source if source is not None else subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        try:
            with selectors.DefaultSelector() as ready:
                ready.register(process.stdout, selectors.EVENT_READ)
                ready.register(process.stderr, selectors.EVENT_READ)
                while ready.get_map():
                    remaining = deadline - time.monotonic()
                    require(remaining > 0, "TIMEOUT")
                    for key, _event in ready.select(remaining):
                        chunk = os.read(key.fd, CHUNK)
                        if not chunk:
                            ready.unregister(key.fileobj)
                        elif key.fileobj is process.stderr:
                            require(len(errors) + len(chunk) <= 16384, "STDERR_LIMIT")
                            errors.extend(chunk)
                        else:
                            received += len(chunk)
                            require(received <= limit, "SIZE_LIMIT")
                            output.write(chunk)
            status = process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise Rejected("TIMEOUT")
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
    if status != 0:
        if missing_prefix is not None and received == 0 and not_found(errors, missing_prefix):
            return None
        raise Rejected(transport_pull_error(errors) if transport_retry else client_error(errors))
    if errors:
        raise Rejected("CLIENT_ERROR" if transport_retry else client_error(errors))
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
        # Suppress ordinary regctl warnings at source. Any remaining stderr fails closed.
        return command([self.client, "--verbosity", "error"] + args, limit, env=self.env, **kwargs)

    def get_manifest(self, digest, limit=CAPSULE_LIMIT):
        return self.call(["manifest", "get", self.repo + "@" + digest, "--format", "raw-body"],
                         limit)

    def blob_exists(self, descriptor):
        digest = descriptor["digest"]
        prefix = "failed to request blob head, digest {}, ref {}:latest: ".format(digest, self.repo)
        value = self.call(["blob", "head", self.repo, digest, "--format",
                           '{{index .RawHeaders "Docker-Content-Digest" 0}} '
                           '{{index .RawHeaders "Content-Length" 0}}'],
                          missing_prefix=prefix)
        if value is None:
            return False
        fields = value.split()
        require(len(fields) == 2 and re.fullmatch(DIGEST.encode("ascii"), fields[0]), "DIGEST_FORMAT")
        require(fields[0] == digest.encode("ascii"), "DIGEST_MISMATCH")
        require(fields[1] == str(descriptor["size"]).encode("ascii"), "SIZE_MISMATCH")
        return True

    def tag_digest(self, tag):
        ref = self.repo + ":" + tag
        prefix = "failed to request manifest head {}: ".format(ref)
        value = self.call(["manifest", "head", ref, "--require-digest"], missing_prefix=prefix)
        if value is None:
            return None
        value = value.strip()
        require(re.fullmatch(DIGEST.encode("ascii"), value), "DIGEST_FORMAT")
        return value.decode("ascii")

    def put_blob(self, descriptor, source):
        digest = descriptor["digest"]
        value = self.call(["blob", "put", self.repo, "--digest", digest], source=source)
        require(value.strip() == digest.encode("ascii") and self.blob_exists(descriptor))

    def put_manifest(self, tag, source, digest):
        value = self.call(["manifest", "put", self.repo + ":" + tag, "--content-type", MANIFEST,
                           "--format", "{{.Manifest.GetDescriptor.Digest}}"],
                          source=source)
        require(value.strip() == digest.encode("ascii"))


def client_error(stderr):
    # Read only client error text before the registry response body.
    line = bytes(stderr).split(b"\n", 1)[0].lower()
    match = re.match(
        rb"^(?:failed to (?:get (?:blob|manifest)|request (?:blob|manifest) head)[^\n]*?: )?"
        rb"request failed: [^\[\n]*\[http ([1-5][0-9]{2})\]:", line)
    if match:
        status = match.group(1)
        if status == b"401":
            return "AUTH_401"
        if status == b"403":
            return "AUTH_403"
        if status in (b"404", b"429"):
            return "HTTP_" + status.decode("ascii")
        return "HTTP_" + chr(status[0]) + "XX"
    if any(marker in line for marker in (
            b"failed to load docker creds", b"error getting credentials", b"authentication",
            b"failed to get token", b"unauthorized", b"denied", b"credential helper",
            b"no basic auth credentials", b"forbidden")):
        return "AUTH"
    if any(marker in line for marker in (b"digest mismatch", b"unexpected digest", b"digest did not match")):
        return "DIGEST_MISMATCH"
    if any(marker in line for marker in (b"invalid digest", b"missing digest", b"unsupported digest")):
        return "DIGEST_FORMAT"
    if any(marker in line for marker in (b"size mismatch", b"short read", b"unexpected eof")):
        return "SIZE_MISMATCH"
    if any(marker in line for marker in (b"x509:", b"tls:")):
        return "TLS"
    if any(marker in line for marker in (b"timeout", b"deadline exceeded")):
        return "TIMEOUT"
    if any(marker in line for marker in (b"dial tcp", b"connection reset", b"connection refused", b"no such host")):
        return "NETWORK"
    if b"template:" in line:
        return "CLIENT_FORMAT"
    return "CLIENT_ERROR"


def transport_pull_error(stderr):
    # Every nonempty line must be recognized as transient to allow a retry.
    reason = "CLIENT_ERROR"
    for line in bytes(stderr).splitlines():
        if not line.strip():
            continue
        if any(marker in line.lower() for marker in (
                b"filesystem layer verification failed", b"failed to verify digest",
                b"failed size validation", b"unexpected commit digest")):
            return "DIGEST_MISMATCH"
        code = client_error(line)
        if code not in {"TIMEOUT", "NETWORK"}:
            return code
        reason = code
    return reason


def not_found(stderr, prefix):
    # The pinned client wraps HTTP failures with the request reference and status.
    expected = (prefix + "request failed: not found [http 404]:").encode("ascii")
    error = bytes(stderr).strip()
    if error == (prefix + "not found [http 404]").encode("ascii"):
        return True
    if not error.startswith(expected):
        return False
    body = error[len(expected):].strip()
    if not body:  # HEAD responses generally have no body.
        return True
    try:
        errors = json_object(body).get("errors")
    except (ValueError, Rejected):
        return False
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


def archive_member(archive, members, name, limit):
    member = members.get(name)
    require(member is not None and member.type in (tarfile.REGTYPE, tarfile.AREGTYPE))
    require(not member.linkname and not member.issparse())
    require(bounded_int(member.size, limit), "SIZE_LIMIT")
    return archive.extractfile(member)


def save_layer_diff_id(stream, descriptor, expected, limit, output):
    magic = stream.read(2)
    stream.seek(0)
    if magic == b"\x1f\x8b":
        digest, size = identity(stream, descriptor["size"])
        require(size == descriptor["size"], "SIZE_MISMATCH")
        require(digest == descriptor["digest"], "DIGEST_MISMATCH")
        stream.seek(0)
        with gzip.GzipFile(fileobj=stream, mode="rb") as raw:
            digest, size = identity(raw, limit, output)
    else:
        # Legacy Docker saves uncompressed tar. Pull validated the registry blob.
        digest, size = identity(stream, limit, output)
    require(size > 0 and digest == expected, "DIGEST_MISMATCH")


def docker_image_layer(stage, repo, digest, config, layers, output, transport=False,
                       verify_only=False, seed_index=-1):
    label = "TRANSPORT" if transport else "BASE"
    ref = repo + "@" + digest
    stage(label + "_PULL")
    pull = ["docker", "pull", "--quiet", "--platform", "linux/amd64", ref]
    if transport and verify_only:
        deadline = time.monotonic() + 300
        try:
            command(pull, 16384, transport_retry=True)
        except Rejected as error:
            if error.code not in {"TIMEOUT", "NETWORK"}:
                raise
            if deadline - time.monotonic() <= 2:
                raise
            time.sleep(2)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            command(pull, 16384, timeout=remaining, transport_retry=True)
    else:
        command(pull, 16384)
    stage(label + "_IMAGE_ID")
    image_id = command(["docker", "image", "inspect", "--format", "{{.Id}}", ref], 4096).strip()
    require(re.fullmatch(DIGEST.encode("ascii"), image_id), "DIGEST_FORMAT")
    require(image_id == config["digest"].encode("ascii"), "DIGEST_MISMATCH")

    stage(label + "_SAVE")
    archive_limit = DOCKER_TRANSPORT_SAVE_LIMIT if transport else DOCKER_BASE_SAVE_LIMIT
    tar_limit = TRANSPORT_TAR_LIMIT if transport else TAR_LIMIT
    with tempfile.TemporaryFile() as saved:
        saved_size = command(["docker", "image", "save", image_id.decode("ascii")], archive_limit,
                             destination=saved)
        saved.seek(0)
        stage(label + "_ARCHIVE")
        with tarfile.open(fileobj=saved, mode="r:") as archive:
            members = {}
            for member in archive:
                require(len(members) < 4096 and member.name not in members)
                require(member.offset_data + member.size <= saved_size)
                members[member.name] = member
            with archive_member(archive, members, "manifest.json", TRANSPORT_DOC_LIMIT) as source:
                entries = json_value(source.read())
            require(isinstance(entries, list) and len(entries) == 1 and isinstance(entries[0], dict))
            config_name = entries[0].get("Config")
            config_hex = config["digest"][7:]
            require(config_name in (config_hex + ".json", "blobs/sha256/" + config_hex))
            names = entries[0].get("Layers")
            require(isinstance(names, list) and len(names) == len(layers))
            require(all(matches(r"(?:blobs/sha256/[0-9a-f]{64}|[0-9a-f]{64}/layer\.tar)", name)
                        and name in members for name in names))

            stage(label + "_CONFIG")
            with archive_member(archive, members, config_name, config["size"]) as source:
                diff_ids = config_diff_ids(source.read(), config, layers, transport=transport)
            stage(label + "_LAYER")
            seed_layer = layers[seed_index]
            with archive_member(archive, members, names[seed_index], max(tar_limit, seed_layer["size"])) as source:
                save_layer_diff_id(source, seed_layer, diff_ids[seed_index], tar_limit, output)
    return diff_ids


def transport_capsule(stage, registry, transport_digest, capsule_digest, verify_only=False):
    stage("TRANSPORT_MANIFEST_GET")
    raw = registry.get_manifest(transport_digest, TRANSPORT_DOC_LIMIT)
    stage("TRANSPORT_MANIFEST")
    config, layers = read_manifest(raw, transport_digest, transport=True)
    output = io.BytesIO()
    docker_image_layer(stage, registry.repo, transport_digest, config, layers, output,
                       transport=True, verify_only=verify_only)
    raw_tar = output.getvalue()

    stage("TRANSPORT_TAR")
    with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:") as archive:
        member = archive.next()
        require(member is not None and member.name == "handoff.zip")
        require(member.type in (tarfile.REGTYPE, tarfile.AREGTYPE))
        require(member.mode & 0o7111 == 0 and not member.linkname and not member.sparse)
        require(not archive.pax_headers and set(member.pax_headers) <= {"atime", "ctime", "mtime"})
        require(bounded_int(member.size, CAPSULE_LIMIT), "SIZE_LIMIT")
        end = member.offset_data + member.size
        padded_end = (end + 511) // 512 * 512
        require(512 <= member.offset_data and padded_end + 1024 <= len(raw_tar))
        require(len(raw_tar) % 512 == 0 and not any(raw_tar[end:]))
        capsule = raw_tar[member.offset_data:end]
    stage("CAPSULE_DIGEST")
    require(hash_bytes(capsule) == capsule_digest, "DIGEST_MISMATCH")
    return capsule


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
    base = BASE
    verified_service = args[:1] == ["--verified-service"]
    prod_candidate = verified_service or args[:1] == ["--prod-candidate"]
    app = prod_candidate or args[:1] == ["--app-base"]
    if app:
        require(len(args) == 9 and matches(DIGEST, args[1]), "DIGEST_FORMAT")
        base = args[1]
        args = args[2:]
    require(len(args) == 7)
    mode, repo, run_id, source_sha, capsule_digest, target_digest, transport_digest = args
    require(mode in ("--verify-only", "--forward"))
    require(matches(re.escape(HOST) + "/" + PART + "/" + PART, repo) and len(repo) <= 255)
    require(matches(r"[0-9]{1,30}", run_id) and matches(r"[0-9a-f]{40}", source_sha))
    require(all(matches(DIGEST, digest) for digest in (capsule_digest, target_digest, transport_digest)),
            "DIGEST_FORMAT")
    mission_rev90 = prod_candidate and repo == HOST + "/tryjoy/meta-chatbot" and base == MISSION_REV90_BASE
    if prod_candidate:
        namespace = HOST + "/tryjoy/"
        require(repo.startswith(namespace))
        service = repo[len(namespace):]
        if verified_service:
            actual = hashlib.sha256(base.encode("ascii")).hexdigest()
            expected = VERIFIED_SERVICE_BASE_HASHES.get(service, ())
            require(any(hmac.compare_digest(actual, pin) for pin in expected))
            tag = "verified-{}-{}".format(source_sha, run_id)
        elif mission_rev90:
            require(source_sha == MISSION_REV90_SOURCE)
            tag = f"mission-rev90-{source_sha}-{run_id}"
        else:
            expected = PROD_CANDIDATE_BASE_HASHES.get(service, ())
            actual = hashlib.sha256(base.encode("ascii")).hexdigest()
            require(any(hmac.compare_digest(actual, pin) for pin in expected))
            tag = f"prod-fastjson-candidate-1.2.84-{run_id}"
    else:
        tag = ("hotfix-{}-{}-1" if app else "test-{}-{}").format(source_sha, run_id)
    stage("CONTEXT")
    execution_context(mode, run_id)
    registry = Registry(repo, config_path)

    capsule = transport_capsule(stage, registry, transport_digest, capsule_digest,
                                verify_only=mode == "--verify-only")
    stage("CAPSULE_ZIP")
    parts = unpack(capsule)
    stage("CAPSULE_METADATA")
    metadata = json_object(parts["metadata.json"])
    require(set(metadata) == META_KEYS)
    require(type(metadata["version"]) is int and metadata["version"] == 1)
    require(metadata["run_id"] == run_id and metadata["source_sha"] == source_sha)
    require(metadata["base_digest"] == base and metadata["manifest_digest"] == target_digest)
    require(all(matches(DIGEST, metadata[key]) for key in
                ("seed_digest", "base_layer_digest", "patch_digest")), "DIGEST_FORMAT")
    require(bounded_int(metadata["seed_size"], LAYER_LIMIT), "SIZE_LIMIT")
    stage("CAPSULE_PATCH_DIGEST")
    require(hash_bytes(parts["patch.zst"]) == metadata["patch_digest"], "DIGEST_MISMATCH")
    manifest = parts["manifest.json"]
    config = parts["config.json"]
    stage("CAPSULE_MANIFEST")
    target_config, layers = read_manifest(manifest, target_digest)
    stage("CAPSULE_CONFIG")
    diff_ids = config_diff_ids(config, target_config, layers)

    stage("BASE_MANIFEST_GET")
    base_manifest = registry.get_manifest(base)
    stage("BASE_MANIFEST")
    base_config, base_layers = read_manifest(base_manifest, base)
    seed_index = -1
    if mission_rev90:
        require(len(base_layers) == 13)
        require(base_layers[-2]["size"] == 274649364 and base_layers[-1]["size"] == 1573)
        seed_index = -2
    require(metadata["base_layer_digest"] == base_layers[seed_index]["digest"])
    with tempfile.TemporaryFile() as tar, tempfile.TemporaryFile() as seed_file:
        base_diff_ids = docker_image_layer(stage, repo, base, base_config, base_layers, tar, seed_index=seed_index)
        stage("SEED")
        tar.seek(0)
        require(not os.environ.get("GZIP"))
        require(command(["gzip", "--rsyncable", "-n", "-1", "-c"], metadata["seed_size"],
                        source=tar, destination=seed_file) == metadata["seed_size"], "SIZE_MISMATCH")
        seed_file.seek(0)
        seed = seed_file.read(metadata["seed_size"])
        require(len(seed) == metadata["seed_size"] and hash_bytes(seed) == metadata["seed_digest"],
                "DIGEST_MISMATCH")

    parents = {}
    if app:
        require(diff_ids[:-1] == base_diff_ids and layers[:-1] == base_layers)
        require(set(parts) == REQUIRED)
    parent_entries = zip(base_diff_ids, base_layers) if app else zip(base_diff_ids[:-1], base_layers[:-1])
    for diff_id, descriptor in parent_entries:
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

    with tempfile.TemporaryFile() as target:
        stage("RESTORE")
        target_last = layers[-1]
        restore(seed, parts["patch.zst"], target, target_last)
        del seed
        target.seek(0)
        layer_diff_id(target, diff_ids[-1])

        if mode == "--verify-only":
            stage("TAG_HEAD")
            current = registry.tag_digest(tag)
            require(current is None or current == target_digest, "TAG_CONFLICT")
            stage("TARGET_LAYER_HEAD")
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
    except (Exception, KeyboardInterrupt) as error:
        if isinstance(error, Rejected):
            code = error.code
        elif isinstance(error, zipfile.BadZipFile):
            code = "ZIP_INVALID"
        elif isinstance(error, tarfile.TarError):
            code = "TAR_INVALID"
        elif isinstance(error, (ValueError, UnicodeError)):
            code = "INVALID_FORMAT"
        elif isinstance(error, OSError):
            code = "IO"
        elif isinstance(error, KeyboardInterrupt):
            code = "INTERRUPTED"
        else:
            code = "INTERNAL"
        print("TRANSFER_FAILED stage={} reason={}".format(current[0], code), flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
