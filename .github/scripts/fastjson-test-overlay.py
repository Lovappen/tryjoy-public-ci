#!/usr/bin/env python3
"""Append a single file replacement to an approved Docker Schema 2 image."""

import copy
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import sys
import tarfile
from pathlib import Path
from zipfile import ZIP_STORED, ZipFile


FASTJSON2_CLASS = "com/alibaba/fastjson2/JSON.class"


class VerificationFailure(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise VerificationFailure(reason)


def sha(stream):
    return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()


def descriptor(path, media_type):
    with path.open("rb") as stream:
        return {"digest": sha(stream), "mediaType": media_type, "size": path.stat().st_size}


def copy_entry(source, result, entry, metadata, replacement):
    with result.open(metadata, "w") as output:
        if replacement is None:
            with source.open(entry) as stream:
                shutil.copyfileobj(stream, output)
        else:
            output.write(replacement)


def fastjson2_inventory_status(library, filename):
    properties_path = "META-INF/maven/com.alibaba.fastjson2/fastjson2/pom.properties"
    records = [entry for entry in library.infolist() if entry.filename == properties_path]
    if not records:
        if (re.fullmatch(r"BOOT-INF/lib/fastjson2-[0-9][^/]*\.jar", filename)
                or any(name == FASTJSON2_CLASS or name.endswith("/" + FASTJSON2_CLASS)
                       for name in library.namelist())):
            return "UNRESOLVED"
        return None
    if len(records) != 1 or not 0 < records[0].file_size <= 16384:
        return "UNRESOLVED"
    properties = set(library.read(records[0]).splitlines())
    if not {b"groupId=com.alibaba.fastjson2", b"artifactId=fastjson2"} <= properties:
        return "UNRESOLVED"
    versions = [line for line in properties if line.startswith(b"version=")]
    if len(versions) != 1:
        return "UNRESOLVED"
    version = re.fullmatch(rb"version=(\d{1,3})\.(\d{1,3})\.(\d{1,3})", versions[0])
    if not version:
        return "UNRESOLVED"
    release = tuple(map(int, version.groups()))
    if release <= (2, 0, 62):
        return "AT_OR_BELOW_2_0_62"
    if release < (2, 0, 65):
        return "BELOW_2_0_65"
    return "AT_OR_ABOVE_2_0_65"


def patch_jar():
    patched_name = "BOOT-INF/lib/fastjson-1.2.84.jar"
    new_content = Path("fastjson.jar").read_bytes()
    properties_path = "META-INF/maven/com.alibaba/fastjson/pom.properties"
    class_path = "com/alibaba/fastjson/JSON.class"
    with ZipFile(io.BytesIO(new_content)) as artifact:
        properties = set(artifact.read(properties_path).splitlines())
        require({b"groupId=com.alibaba", b"artifactId=fastjson", b"version=1.2.84"} <= properties
                and artifact.namelist().count(class_path) == 1, "Unexpected replacement artifact identity")
    with ZipFile("base.jar") as source:
        names = source.namelist()
        require(len(names) == len(set(names)), "Duplicate entry")
        require(all(not e.flag_bits & 1 for e in source.infolist()), "Encrypted archive")
        require(not any(re.fullmatch(r"META-INF/(?:[^/]+\.(?:SF|RSA|DSA|EC)|SIG-[^/]+)", n, re.I)
                        for n in names), "Signed archive")
        manifest = source.read("META-INF/MANIFEST.MF")
        require(re.search(br"(?m)^Main-Class: org\.springframework\.boot\.loader\.(?:launch\.)?JarLauncher\r?$",
                          manifest) and re.search(br"(?m)^Start-Class: [^\r\n]+\r?$", manifest),
                "Unsupported Spring Boot launcher")
        candidates = [n for n in names if re.fullmatch(r"BOOT-INF/lib/fastjson(?:[-.][^/]*)?\.jar", n)]
        require(len(candidates) == 1, "Expected one Fastjson dependency")
        original = candidates[0]
        require(original == "BOOT-INF/lib/fastjson-1.2.83.jar", "Unexpected Fastjson release")
        require(source.getinfo(original).compress_type == ZIP_STORED, "Compressed nested dependency")
        require("BOOT-INF/classes/" + class_path not in names and class_path not in names,
                "Duplicate Fastjson class in the application JAR")
        inventory = set()
        if FASTJSON2_CLASS in names or "BOOT-INF/classes/" + FASTJSON2_CLASS in names:
            inventory.add("UNRESOLVED")
        for name in names:
            if name.startswith("BOOT-INF/lib/") and name.endswith(".jar") and name != original:
                with source.open(name) as nested, ZipFile(nested) as library:
                    require(not any(entry == class_path or entry.endswith("/" + class_path)
                                    for entry in library.namelist()), "Duplicate nested Fastjson class")
                    result = fastjson2_inventory_status(library, name)
                    if result:
                        inventory.add(result)
        with os.fdopen(3, "w", closefd=False) as diagnostic:
            print("STATUS: Fastjson2 application JAR inventory " + ",".join(sorted(inventory or {"NONE"})),
                  file=diagnostic)
        changes = {original: new_content}
        for name in ("BOOT-INF/classpath.idx", "BOOT-INF/layers.idx"):
            if name in names:
                data = source.read(name)
                token = ('"' + original + '"').encode()
                count = data.count(token)
                require(count <= 1 and data.count(original.encode()) == count, "Unsupported index reference")
                if name.endswith("classpath.idx"):
                    require(count == 1, "Fastjson missing in classpath index")
                if count:
                    changes[name] = data.replace(token, ('"' + patched_name + '"').encode())
        with ZipFile("patched.jar", "w") as result:
            result.comment = source.comment
            for entry in source.infolist():
                metadata = copy.copy(entry)
                if entry.filename == original:
                    metadata.filename = patched_name
                    metadata.orig_filename = patched_name
                copy_entry(source, result, entry, metadata, changes.get(entry.filename))
                # ZipFile substitutes mode 0600 for a zero attribute on write. The
                # central-directory record is emitted at close and can keep the original.
                metadata.external_attr = entry.external_attr
        with ZipFile("patched.jar") as result:
            expected = [patched_name if n == original else n for n in names]
            require(result.namelist() == expected and result.comment == source.comment, "Archive structure changed")
            preserved = ("date_time", "compress_type", "comment", "extra", "create_system",
                         "create_version", "extract_version", "internal_attr", "external_attr")
            for old, new in zip(source.infolist(), result.infolist(), strict=True):
                require(all(getattr(old, field) == getattr(new, field) for field in preserved),
                        "Archive entry metadata changed")
                if old.filename in changes:
                    require(result.read(new) == changes[old.filename], "Replacement content differs")
                else:
                    with source.open(old) as before, result.open(new) as after:
                        require(sha(before) == sha(after), "Unrelated entry content changed")


def prepare_layer(module, jar, transform=patch_jar):
    with tarfile.open("service.tar", "r:") as app:
        jars = app.getmembers()
        require(len(jars) == 1 and jars[0].name == jar and jars[0].isfile(),
                "Expected the regular application JAR")
        metadata = copy.copy(jars[0])
        require(not metadata.pax_headers and not metadata.sparse, "Unsupported file metadata")
        with app.extractfile(metadata) as source, open("base.jar", "wb") as output:
            shutil.copyfileobj(source, output)
    transform()
    metadata.name = f"home/webapps/{module}/{jar}"
    metadata.size = Path("patched.jar").stat().st_size
    with tarfile.open("layer.tar", "w", format=tarfile.USTAR_FORMAT) as layer, open("patched.jar", "rb") as jar:
        layer.addfile(metadata, jar)
    with open("layer.tar.gz", "wb") as output:
        with gzip.GzipFile(filename="", fileobj=output, mode="wb", mtime=0) as zipped, open("layer.tar", "rb") as raw:
            raw_digest = sha(raw)
            raw.seek(0)
            shutil.copyfileobj(raw, zipped)
    with gzip.open("layer.tar.gz") as raw:
        require(sha(raw) == raw_digest, "Layer compression differs")
    with tarfile.open("layer.tar.gz", "r:gz") as layer, open("patched.jar", "rb") as expected:
        entries = layer.getmembers()
        require(len(entries) == 1 and entries[0].name == metadata.name and entries[0].isfile(),
                "Unexpected layer contents")
        with layer.extractfile(entries[0]) as archive:
            require(sha(archive) == sha(expected), "Layer file differs")
    return raw_digest


def extract_saved_config(digest):
    require(re.fullmatch(r"[0-9a-f]{64}", digest), "Invalid config digest syntax")
    expected_files = {f"blobs/sha256/{digest}", f"{digest}.json"}
    with tarfile.open("base-image.tar", "r:") as archive:
        candidates = []
        inventories = []
        for entry in archive:
            if entry.name in expected_files:
                candidates.append(entry)
            elif entry.name == "manifest.json":
                inventories.append(entry)
        require(len(inventories) == 1 and inventories[0].isfile()
                and 0 < inventories[0].size <= 1024 * 1024, "Unsupported Docker archive manifest")
        require(len(candidates) == 1 and candidates[0].isfile()
                and 0 < candidates[0].size <= 2 * 1024 * 1024, "Unsupported Docker archive config")
        with archive.extractfile(inventories[0]) as stream:
            images = json.load(stream)
        require(isinstance(images, list) and len(images) == 1 and isinstance(images[0], dict)
                and images[0].get("Config") == candidates[0].name,
                "Docker archive does not identify the expected config")
        with archive.extractfile(candidates[0]) as stream:
            Path("base-config.json").write_bytes(stream.read())


def prepare_image(module, jar, transform=patch_jar, history="Replace the nested Fastjson dependency with version 1.2.84"):
    config_type = "application/vnd.docker.container.image.v1+json"
    layer_type = "application/vnd.docker.image.rootfs.diff.tar.gzip"
    manifest_type = "application/vnd.docker.distribution.manifest.v2+json"
    manifest = json.loads(Path("base-manifest.json").read_bytes())
    config = json.loads(Path("base-config.json").read_bytes())
    require(manifest["schemaVersion"] == 2 and manifest["mediaType"] == manifest_type,
            "Unsupported Docker manifest")
    require(manifest["config"] == descriptor(Path("base-config.json"), config_type),
            "Base config descriptor differs")
    require((config["os"], config["architecture"], config["rootfs"]["type"]) == ("linux", "amd64", "layers"),
            "Unsupported platform or root filesystem")
    require(len(config["rootfs"]["diff_ids"]) == len(manifest["layers"])
            and all(layer["mediaType"] == layer_type for layer in manifest["layers"]),
            "Unsupported layer layout")
    require(len([entry for entry in config["history"] if not entry.get("empty_layer")]) == len(manifest["layers"]),
            "Inconsistent base history")
    raw_digest = prepare_layer(module, jar, transform)
    target_config = copy.deepcopy(config)
    target_config["rootfs"]["diff_ids"].append(raw_digest)
    target_config["history"].append({"created_by": history})
    Path("config.json").write_bytes(json.dumps(target_config, separators=(",", ":")).encode())
    manifest["config"] = descriptor(Path("config.json"), config_type)
    manifest["layers"].append(descriptor(Path("layer.tar.gz"), layer_type))
    Path("manifest.json").write_bytes(json.dumps(manifest, separators=(",", ":")).encode())


if __name__ == "__main__":
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "--extract-config":
            extract_saved_config(sys.argv[2])
        else:
            prepare_image(*sys.argv[1:])
    except VerificationFailure as failure:
        # Only locally defined verification messages are emitted to the public job log.
        with os.fdopen(3, "w", closefd=False) as diagnostic:
            print(f"STATUS: {failure}", file=diagnostic)
        sys.exit(1)
