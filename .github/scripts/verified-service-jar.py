#!/usr/bin/env python3
"""Prepare a Docker layer from an incremental Java 8 overlay verified on the hosted runner."""

import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path


SCRIPTS = Path(__file__).resolve().parent
VERSIONS = {"admin": "1.17.0-SNAPSHOT", "game": "1.18.0-SNAPSHOT"}
COMMIT_LABEL = "tryfun.git.sha"
COMMIT = re.compile(r"[0-9a-f]{40}")
SPRING_CORE = re.compile(r"BOOT-INF/lib/spring-core-([0-9]+\.[0-9]+\.[0-9]+(?:\.[A-Za-z0-9]+)?)\.jar")
MAVEN_CENTRAL = ("repo.maven.apache.org", "repo1.maven.org")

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


def fetch_tool(directory, group, artifact, version, sha256=None):
    filename = f"{artifact}-{version}.jar"
    relative = f"{group.replace('.', '/')}/{artifact}/{version}/{filename}"
    partial = directory / f"{filename}.part"
    checksum = directory / "checksum.part"
    for host in MAVEN_CENTRAL:
        url = f"https://{host}/maven2/{relative}"
        partial.unlink(missing_ok=True)
        checksum.unlink(missing_ok=True)
        algorithm = "sha256"
        expected = sha256
        if expected is None:
            # Older Spring releases publish only the SHA-1 checksum on Maven Central.
            if fetch(url + ".sha256", checksum, 512):
                width = 64
            elif fetch(url + ".sha1", checksum, 512):
                algorithm, width = "sha1", 40
            else:
                continue
            value = checksum.read_bytes().strip()
            if not re.fullmatch(rb"[0-9a-fA-F]{%d}" % width, value):
                continue
            expected = value.decode("ascii").lower()
        if fetch(url, partial, 12 * 1024 * 1024):
            with partial.open("rb") as stream:
                actual = hashlib.file_digest(stream, algorithm).hexdigest()
            if actual == expected:
                partial.rename(directory / filename)
                checksum.unlink(missing_ok=True)
                return
    raise VerificationError(f"maven_{artifact}")


def spring_version():
    with zipfile.ZipFile("base.jar") as archive:
        versions = [match[1] for name in archive.namelist() if (match := SPRING_CORE.fullmatch(name))]
    require(len(versions) == 1, "spring_core_inventory")
    return versions[0]


def verify_checkout(source, candidate, environment):
    head = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD^{commit}"], cwd=source, env=environment,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30, check=False,
    )
    require(head.returncode == 0 and head.stdout.strip() == candidate.encode("ascii"), "candidate_checkout")


def patch_service(service, baseline, candidate, source, environment):
    spring = spring_version()
    with tempfile.TemporaryDirectory(prefix=".verified-service-", dir=Path.cwd()) as temporary:
        directory = Path(temporary)
        fetch_tool(directory, "org.springframework", "spring-test", spring)
        for tool in TOOLS:
            fetch_tool(directory, *tool)
        report("STATUS: Java overlay tools verified")
        result = subprocess.run(
            [sys.executable, str(SCRIPTS / "verified-java-overlay.py"), "--service", service,
             "--baseline", baseline, "--source", str(source), "--jar", "base.jar",
             "--output", "patched.jar", "--tools", str(directory)],
            env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, pass_fds=(3,),
            timeout=1200, check=False,
        )
        require(result.returncode == 0, "java_overlay")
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
    require(labels is None or COMMIT_LABEL not in labels or labels[COMMIT_LABEL] == baseline, "baseline_label")
    module = f"tryfun-{service}-server"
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
