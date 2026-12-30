#!/usr/bin/env python3
"""Prepare a Docker layer from an incremental Java 8 overlay verified on the hosted runner."""

import hashlib
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path


SCRIPTS = Path(__file__).resolve().parent
VERSIONS = {"app": "1.18.0-SNAPSHOT", "admin": "1.17.0-SNAPSHOT", "game": "1.18.0-SNAPSHOT"}
COMMIT_LABEL = "tryfun.git.sha"
COMMIT = re.compile(r"[0-9a-f]{40}")
IMAGE_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
# Digest hash -> hash of the newline-delimited service, image label, source baseline and digest.
REVIEWED_BASE_IMAGE_IDENTITIES = {
    "1c0ee2424d12c135b26bb0347f512ac182af2203a38c097343a5df1a61369817":
        "b145561a5c709e5e0c4a9fffd09f3411df195b41d0d55cccfc64a336c79334bc",
    "2cd8306c3f5dfcef0b0b3c4e12c1a25ef22f46661f8ae7ce53a9f6bb9055fd82":
        "3595c96ba4ee9f18e3958e5730f681c2d0571da1e0a00a3bcb62ce14ecef52f6",
}
SPRING_CORE = re.compile(r"BOOT-INF/lib/spring-core-([0-9]+\.[0-9]+\.[0-9]+(?:\.[A-Za-z0-9]+)?)\.jar")
MAVEN_CENTRAL = ("repo.maven.apache.org", "repo1.maven.org")
RUNNER_IMAGE = "docker.io/library/python@sha256:b22e52bebdec5808415a214c52d9d46018095cdd48f998fb547ff481e5c8bbba"
SIMPLE_TEST = re.compile(rb"[A-Za-z_][A-Za-z_0-9]{0,127}")
SPRING_TEST_SHA256 = {
    # Spring Boot 2.6.8 dependency management.
    "5.3.20": "50a52371fca2701271d52e7a7177572ae92931bbe184497f19a6406236aaf3ab",
}
JAVA_FAILURES = frozenset((
    "arguments", "archive_entry_metadata", "baseline_ancestry", "baseline_id",
    "binary_compatibility", "boot_classpath_index", "boot_library_compression", "candidate_digest",
    "class_baseline_mismatch", "class_owner_conflict", "duplicate_java_owner", "duplicate_resource_owner",
    "duplicate_zip_entry", "fastjson_digest", "fastjson_inventory", "fastjson_version", "git_blob",
    "git_diff", "git_status", "input_or_archive", "input_path", "java_version", "javac_version",
    "jdk8_required", "mapper_baseline_mismatch", "mapper_owner_conflict", "missing_compiler_output",
    "module_jar_identity", "module_jar_inventory", "new_class_already_present", "no_production_changes",
    "required_test_missing", "signed_overlay_target", "source_compile", "source_path", "spring_test_version",
    "test_approvals", "test_compile", "test_run", "test_selectors", "timeout", "tool_inventory", "tool_path",
    "unchanged_entry_digest", "unexpected", "unexpected_compiler_output", "unsafe_checkout_path",
    "unsafe_test_path", "unsafe_zip_entry", "unsupported_change", "unsupported_file", "unsupported_module",
    "worktree_blob_mismatch", "worktree_not_clean", "zip_integrity", "zip_inventory", "diff_shape",
    "replacement_digest", "server_classes_missing", "unsupported_processor",
))

# SHA-256 of the fixed Maven Central artifacts. Spring Test follows Spring Core in the base JAR.
TOOLS = (
    ("org.junit.platform", "junit-platform-console-standalone", "1.9.3",
     "45e90d893561d813a64559554647eea5e74acaa9c8cb1fed1340d192f34689e2"),
    ("org.mockito", "mockito-core", "4.11.0",
     "4b909690cab288c761eb94c0bf0e814496cf3921d8affac84cd87774530351e5"),
    ("org.mockito", "mockito-junit-jupiter", "4.11.0",
     "f4b3694f60fccc7b520d8aea9b6c827d8e9949b652cad09fce10b546bf3ac537"),
    ("net.bytebuddy", "byte-buddy", "1.12.19",
     "030704139e46f32c38d27060edee9e0676b0a0fff8a8be53461515154ba8a7be"),
    ("net.bytebuddy", "byte-buddy-agent", "1.12.19",
     "3a70240de7cdcde04e7c504c2327d7035b9c25ae0206881e3bf4e6798a273ed8"),
    ("org.objenesis", "objenesis", "3.3",
     "02dfd0b0439a5591e35b708ed2f5474eb0948f53abf74637e959b8e4ef69bfeb"),
    ("org.projectlombok", "lombok", "1.18.44",
     "c6e91bfdc358bb1efb25ee185e95aaf9b600043e5f81d03bd76aefc01035bf86"),
    ("org.hamcrest", "hamcrest", "2.2",
     "5e62846a89f05cd78cd9c1a553f340d002458380c320455dd1f8fc5497a8a1c1"),
    ("com.jayway.jsonpath", "json-path", "2.7.0",
     "de82f0e4602eea0187df36779ae8cfc1653b6d920125674af4d365d0bca59508"),
    ("net.minidev", "json-smart", "2.5.2",
     "4fbdedb0105cedc7f766b95c297d2e88fb6a560da48f3bbaa0cc538ea8b7bf71"),
    ("net.minidev", "accessors-smart", "2.5.2",
     "9b8a7bc43861d6156c021166d941fb7dddbe4463e2fa5ee88077e4b01452a836"),
    ("org.ow2.asm", "asm", "9.7.1",
     "8cadd43ac5eb6d09de05faecca38b917a040bb9139c7edeb4cc81c740b713281"),
)


class VerificationError(Exception):
    pass


def require(condition, stage):
    if not condition:
        raise VerificationError(stage)


def report(message):
    os.write(3, (message + "\n").encode("ascii"))


def load_overlay():
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("fastjson_test_overlay", SCRIPTS / "fastjson-test-overlay.py")
    overlay = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(overlay)
    return overlay


def fetch(url, output, limit):
    return subprocess.run(
        ["curl", "--disable", "--fail", "--silent", "--proto", "=https",
         "--connect-timeout", "8", "--max-time", "20", "--max-filesize", str(limit),
         "--retry", "2", "--retry-connrefused", "--retry-max-time", "30",
         "--output", str(output), url],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=55, check=False,
    ).returncode == 0


def fetch_tool(directory, group, artifact, version, sha256):
    filename = f"{artifact}-{version}.jar"
    relative = f"{group.replace('.', '/')}/{artifact}/{version}/{filename}"
    partial = directory / f"{filename}.part"
    for host in MAVEN_CENTRAL:
        url = f"https://{host}/maven2/{relative}"
        partial.unlink(missing_ok=True)
        if fetch(url, partial, 12 * 1024 * 1024):
            with partial.open("rb") as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
            if actual == sha256:
                partial.rename(directory / filename)
                return
    raise VerificationError(f"maven_{artifact}")


def spring_version():
    with zipfile.ZipFile("base.jar") as archive:
        versions = [match[1] for name in archive.namelist() if (match := SPRING_CORE.fullmatch(name))]
    require(len(versions) == 1, "spring_core_inventory")
    require(versions[0] in SPRING_TEST_SHA256, "spring_test_not_pinned")
    return versions[0]


def verify_checkout(source, candidate, environment):
    head = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD^{commit}"], cwd=source, env=environment,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30, check=False,
    )
    require(head.returncode == 0 and head.stdout.strip() == candidate.encode("ascii"), "candidate_checkout")


def approvals(path):
    require(stat.S_ISREG(path.lstat().st_mode) and path.stat().st_size <= 8192, "test_approvals")
    names = path.read_bytes().splitlines()
    require(0 < len(names) <= 100 and all(SIMPLE_TEST.fullmatch(name) for name in names)
            and len(set(names)) == len(names), "test_approvals")


def verified_diagnostics(log):
    log.seek(0)
    require(os.fstat(log.fileno()).st_size <= 16384, "java_diagnostics")
    digests = []
    for line in log.read().splitlines():
        digest = re.fullmatch(rb"overlay_digest=([a-f0-9]{64})", line)
        if digest:
            digests.append(digest[1].decode("ascii"))
            continue
        failure = re.fullmatch(rb"overlay failed stage=([a-z_]+)", line)
        if (line == b"overlay verified"
                or re.fullmatch(rb"test_run (?:passed|failed_test)=[1-9][0-9]{0,5}", line)
                or re.fullmatch(rb"(?:source|test)_compile file=[1-9][0-9]{0,3} line=[1-9][0-9]{0,6}", line)
                or re.fullmatch(rb"test_failure suite=[0-9]{1,3} line=[0-9]{1,6} code=[0-9]{1,2}", line)
                or re.fullmatch(rb"abi_failure file=[0-9]{1,4} header=[01] members=[0-9]{1,5}", line)
                or failure and failure[1].decode("ascii") in JAVA_FAILURES):
            report(line.decode("ascii"))
    return digests


def container_overlay(service, baseline, source, directory, tools, tests, environment):
    jdk = Path(environment["JAVA_HOME"]).resolve(strict=True)
    require((jdk / "bin" / "java").is_file() and (jdk / "bin" / "javac").is_file(), "jdk_path")
    work = directory / "work"
    work.mkdir()
    container_id = directory / "container.id"
    docker_env = {"PATH": environment["PATH"], "HOME": str(directory), "LANG": "C.UTF-8"}
    pulled = subprocess.run(["docker", "pull", "--platform", "linux/amd64", RUNNER_IMAGE],
                            env=docker_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            timeout=240, check=False)
    require(pulled.returncode == 0, "java_container_pull")
    command = [
        "docker", "run", "--rm", "--pull=never", "--platform", "linux/amd64", "--cidfile", str(container_id),
        "--network", "none", "--log-driver", "none", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--read-only", "--user", f"{os.getuid()}:{os.getgid()}", "--pids-limit", "512",
        "--tmpfs", "/tmp:rw,nosuid,nodev,mode=1777", "--workdir", "/work",
        "--env", "HOME=/tmp", "--env", "GIT_OPTIONAL_LOCKS=0", "--env", "JAVA_HOME=/jdk",
        "--env", "PATH=/jdk/bin:/usr/local/bin:/usr/bin:/bin", "--env", "LANG=C.UTF-8",
    ]
    for path, target, access in (
        (source, "/source", "readonly"),
        (tests, "/approved-tests.txt", "readonly"),
        (jdk, "/jdk", "readonly"),
        (SCRIPTS, "/scripts", "readonly"),
        (tools, "/tools", "readonly"),
        (Path("base.jar").resolve(), "/base.jar", "readonly"),
        (work, "/work", ""),
    ):
        require("," not in str(path), "java_mount_path")
        mode = f",{access}" if access else ""
        command.extend(("--mount", f"type=bind,src={path},dst={target}{mode}"))
    command.extend((
        RUNNER_IMAGE, "bash", "-c", 'exec 3>&1; exec python3 "$@"', "overlay",
        "/scripts/verified-java-overlay.py", "--service", service, "--baseline", baseline,
        "--source", "/source", "--jar", "/base.jar", "--output", "/work/patched.jar",
        "--tools", "/tools", "--approved-tests", "/approved-tests.txt",
    ))
    try:
        with tempfile.TemporaryFile(dir=directory) as log:
            result = subprocess.run(command, env=docker_env, stdout=log, stderr=subprocess.DEVNULL,
                                    timeout=1200, check=False)
            digests = verified_diagnostics(log)
        require(result.returncode == 0, "java_overlay")
        require(len(digests) == 1, "java_output_digest")
    finally:
        if container_id.is_file():
            cid = container_id.read_text().strip()
            if re.fullmatch(r"[0-9a-f]{64}", cid):
                subprocess.run(["docker", "rm", "-f", cid], env=docker_env, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=30, check=False)
    patched = work / "patched.jar"
    metadata = patched.lstat()
    require(stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1
            and 0 < metadata.st_size <= 1024 * 1024 * 1024, "java_output")
    with patched.open("rb") as built, Path("patched.jar").open("xb") as output:
        require(hashlib.file_digest(built, "sha256").hexdigest() == digests[0], "java_output_digest")
        built.seek(0)
        shutil.copyfileobj(built, output)


def patch_service(service, baseline, candidate, source, environment):
    spring = spring_version()
    tests = Path("approved-tests.txt").absolute()
    approvals(tests)
    with tempfile.TemporaryDirectory(prefix=".verified-service-", dir=Path.cwd()) as temporary:
        directory = Path(temporary)
        tools = directory / "tools"
        tools.mkdir()
        fetch_tool(tools, "org.springframework", "spring-test", spring, SPRING_TEST_SHA256[spring])
        for tool in TOOLS:
            fetch_tool(tools, *tool)
        report("STATUS: Java overlay tools verified")
        container_overlay(service, baseline, source, directory, tools, tests, environment)
        verify_checkout(source, candidate, environment)


def update_label(overlay, candidate):
    config_path = Path("config.json")
    manifest_path = Path("manifest.json")
    config = json.loads(config_path.read_bytes())
    manifest = json.loads(manifest_path.read_bytes())
    labels = config["config"].get("Labels")
    if labels is None:
        labels = {}
        config["config"]["Labels"] = labels
    labels[COMMIT_LABEL] = candidate
    config_path.write_bytes(json.dumps(config, separators=(",", ":")).encode())
    manifest["config"] = overlay.descriptor(config_path, manifest["config"]["mediaType"])
    manifest_path.write_bytes(json.dumps(manifest, separators=(",", ":")).encode())


def run(args):
    require(len(args) == 3, "arguments")
    service, baseline, candidate = args
    require(service in VERSIONS and COMMIT.fullmatch(baseline) and COMMIT.fullmatch(candidate)
            and baseline != candidate, "arguments")
    environment = {key: os.environ[key] for key in ("PATH", "JAVA_HOME", "LANG", "LC_ALL", "TZ", "HOME")
                   if key in os.environ}
    source = Path("source").absolute()
    require(source.is_dir() and source.resolve() == source, "source_directory")
    verify_checkout(source, candidate, environment)
    base_config = json.loads(Path("base-config.json").read_bytes())
    labels = base_config["config"].get("Labels")
    require(labels is None or isinstance(labels, dict), "base_labels")
    spec = json.loads(Path("spec.json").read_bytes())
    digest = spec.get("digest")
    require(isinstance(digest, str) and IMAGE_DIGEST.fullmatch(digest), "baseline_identity")
    expected_identity = REVIEWED_BASE_IMAGE_IDENTITIES.get(hashlib.sha256(digest.encode("ascii")).hexdigest())
    if expected_identity is not None:
        label = (labels or {}).get(COMMIT_LABEL)
        require(isinstance(label, str) and COMMIT.fullmatch(label), "baseline_identity")
        identity = "\n".join((service, label, baseline, digest)).encode("ascii")
        require(hashlib.sha256(identity).hexdigest() == expected_identity, "baseline_identity")
    else:
        require(labels is None or COMMIT_LABEL not in labels or labels[COMMIT_LABEL] == baseline, "baseline_label")
        if service == "app":
            require(labels is not None and labels.get(COMMIT_LABEL) == baseline, "baseline_label")
    module = "tryfun-app" if service == "app" else f"tryfun-{service}-server"
    jar = f"{module}-{VERSIONS[service]}.jar"
    overlay = load_overlay()
    try:
        overlay.prepare_image(
            module, jar, lambda: patch_service(service, baseline, candidate, source, environment),
            history=f"Apply verified {service} Java overlay for Git commit {candidate}",
        )
    except overlay.VerificationFailure:
        raise VerificationError("image_overlay") from None
    update_label(overlay, candidate)


def main():
    try:
        run(sys.argv[1:])
    except VerificationError as error:
        report(f"STATUS: verified service overlay failed stage={error}")
        return 1
    except subprocess.TimeoutExpired:
        report("STATUS: verified service overlay failed stage=timeout")
        return 1
    except Exception:
        report("STATUS: verified service overlay failed stage=input_or_archive")
        return 1
    report("PASS: verified service image overlay prepared")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
