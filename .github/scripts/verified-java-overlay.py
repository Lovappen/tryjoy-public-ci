#!/usr/bin/env python3
"""Build and verify a Java-only Spring Boot overlay inside a private runner directory."""

import argparse
import copy
import hashlib
import io
import os
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as xml
import zipfile
from pathlib import Path


CLASSES = "BOOT-INF/classes/"
LIBRARIES = "BOOT-INF/lib/"
FASTJSON = LIBRARIES + "fastjson-1.2.84.jar"
MODULES = ("common", "pojo", "server")
BASE_TESTS = {
    "admin": (
        "UserDlcGrantServiceImplTest",
        "UserDlcGrantControllerTest",
        "UserDlcGrantReclaimWorkflowTest",
    ),
    "game": (
        "GamePassPurchasedGrantTest",
        "GamePassRefundControllerTest",
        "GamePassAttributionTest",
        "GameAdminVipGrantControllerTest",
    ),
}


class VerificationError(Exception):
    pass


class QuietParser(argparse.ArgumentParser):
    def error(self, _message):
        raise VerificationError("arguments")


def require(condition, code):
    if not condition:
        raise VerificationError(code)


def report(message):
    os.write(3, (message + "\n").encode("ascii"))


def command(arguments, phase, cwd=None, timeout=300):
    result = subprocess.run(arguments, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            timeout=timeout, check=False)
    if result.returncode:
        if phase in ("source_compile", "test_compile"):
            lines = re.findall(rb"(?m)^.*?\.java:(\d{1,7}):\s+(?:error|warning):", result.stdout)
            for line in dict.fromkeys(lines):
                report(f"{phase} diagnostic_line={int(line)}")
        raise VerificationError(phase)
    return result.stdout


def changes(service, source, baseline):
    require(source.is_absolute() and source == source.resolve(), "source_path")
    require(re.fullmatch(r"[0-9a-f]{40}", baseline), "baseline_id")
    require(not command(["git", "status", "--porcelain=v1", "-z"], "git_status", source),
            "worktree_not_clean")
    command(["git", "merge-base", "--is-ancestor", baseline, "HEAD"], "baseline_ancestry", source)
    raw = command(["git", "diff", "--no-renames", "--name-status", "-z", baseline, "HEAD", "--"],
                  "git_diff", source)
    records = raw.decode("ascii").split("\0")
    require(records[-1] == "" and len(records) % 2 == 1 and len(records) > 1, "diff_shape")
    java = {}
    resources = {}
    tests = set()
    java_pattern = re.compile(r"(main|test)/java/(com/tryfun/" + service
                              + r"/(?:[A-Za-z_][A-Za-z0-9_]*/)*[A-Za-z_][A-Za-z0-9_]*\.java)")
    mapper_pattern = re.compile(r"main/resources/(mapper/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.xml)")
    module_pattern = re.compile(r"tryfun-" + service + r"-(common|pojo|server)/src/(.+)")
    for status, name in zip(records[:-1:2], records[1::2]):
        require(status in ("A", "M"), "unsupported_change")
        code_path = module_pattern.fullmatch(name)
        require(code_path, "unsupported_module")
        module, relative = code_path.groups()
        path = source / name
        require(path.is_file() and path.resolve() == path, "unsafe_checkout_path")
        blob = command(["git", "show", f"HEAD:{name}"], "git_blob", source)
        require(path.read_bytes() == blob, "worktree_blob_mismatch")
        java_match = java_pattern.fullmatch(relative)
        if java_match:
            kind, java_path = java_match.groups()
            if kind == "test":
                tests.add(path)
            else:
                binary = java_path.removesuffix(".java")
                require(binary not in java, "duplicate_java_owner")
                java[binary] = (module, path, status)
            continue
        mapper_match = mapper_pattern.fullmatch(relative)
        require(mapper_match, "unsupported_file")
        key = module, mapper_match.group(1)
        require(key not in resources, "duplicate_resource_owner")
        resources[key] = (blob, status)
    require(java or resources, "no_production_changes")
    return java, resources, tests


def digest(archive, entry):
    with archive.open(entry) as stream:
        return hashlib.file_digest(stream, "sha256").digest()


def inventory(archive, unsigned=False):
    entries = {entry.filename: entry for entry in archive.infolist()}
    require(len(entries) == len(archive.infolist()), "duplicate_zip_entry")
    require(all(name and not name.startswith("/") and "\\" not in name
                and ".." not in name.split("/") for name in entries), "unsafe_zip_entry")
    if unsigned:
        require(not any(re.fullmatch(r"META-INF/[^/]+\.(SF|[RD]SA|EC)", name, re.I)
                        for name in entries), "signed_overlay_target")
    return entries


def module_jars(service, entries):
    result = {}
    for module in ("common", "pojo"):
        pattern = rf"{LIBRARIES}tryfun-{service}-{module}-[^/]+\.jar"
        candidates = [name for name in entries if re.fullmatch(pattern, name)]
        require(len(candidates) == 1, "module_jar_inventory")
        result[module] = candidates[0]
    return result


def boot_paths(archive, directory):
    entries = inventory(archive, unsigned=True)
    libraries = [entry for name, entry in entries.items()
                 if name.startswith(LIBRARIES) and name.endswith(".jar") and not entry.is_dir()]
    require(any(name.startswith(CLASSES) and name.endswith(".class") for name in entries),
            "server_classes_missing")
    require(libraries and all(entry.compress_type == zipfile.ZIP_STORED for entry in libraries),
            "boot_library_compression")
    require([entry.filename for entry in libraries if re.fullmatch(
        rf"{LIBRARIES}fastjson-[^/]+\.jar", entry.filename)] == [FASTJSON], "fastjson_inventory")
    with zipfile.ZipFile(io.BytesIO(archive.read(FASTJSON))) as dependency:
        pom = "META-INF/maven/com.alibaba/fastjson/pom.properties"
        require(pom in dependency.namelist()
                and b"version=1.2.84" in dependency.read(pom).splitlines()
                and "com/alibaba/fastjson/JSON.class" in dependency.namelist(), "fastjson_version")

    for entry in entries.values():
        if entry.filename.startswith(CLASSES) and not entry.is_dir():
            archive.extract(entry, directory)
    for entry in libraries:
        archive.extract(entry, directory)
    if "BOOT-INF/classpath.idx" in entries:
        index = archive.read("BOOT-INF/classpath.idx").decode("utf-8")
        names = re.findall(r'(?m)^- "(BOOT-INF/lib/[^"/]+\.jar)"$', index)
        require(len(names) == len(libraries) and set(names) == {item.filename for item in libraries},
                "boot_classpath_index")
    else:
        names = [entry.filename for entry in libraries]
    return [directory / CLASSES, *(directory / name for name in names)]


def class_owner(name):
    return name.removesuffix(".class").split("$", 1)[0]


def old_source_entries(archive, module, prefix, java, resources):
    entries = inventory(archive, unsigned=True)
    removed = set()
    for binary, (owner, _, status) in java.items():
        candidates = {name for name in entries if name.startswith(prefix) and name.endswith(".class")
                      and class_owner(name.removeprefix(prefix)) == binary}
        if module != owner:
            require(not candidates, "class_owner_conflict")
            continue
        require((prefix + binary + ".class" in candidates) == (status == "M"), "class_baseline_mismatch")
        require(status != "A" or not candidates, "new_class_already_present")
        removed.update(candidates)
    for (owner, relative), (_, status) in resources.items():
        if owner == module:
            name = prefix + relative
            require((name in entries) == (status == "M"), "mapper_baseline_mismatch")
            if name in entries:
                removed.add(name)
        elif prefix + relative in entries:
            raise VerificationError("mapper_owner_conflict")
    return removed


def javac(output, cp, sources, lombok, phase):
    output.mkdir()
    if not sources:
        return
    processor = ["-proc:none"]
    if lombok:
        processor = ["-processorpath", str(lombok),
                     "-processor", "lombok.launch.AnnotationProcessorHider$AnnotationProcessor"]
    command(["javac", "-parameters", "-g", "-encoding", "UTF-8", "-implicit:none", "-sourcepath", "",
             *processor, "-classpath", os.pathsep.join(map(str, cp)), "-d", str(output),
             *map(str, sorted(sources))], phase)


def compile_entries(compiled, java, resources):
    result = {module: {} for module in MODULES}
    generated = {}
    for path in compiled.rglob("*"):
        if path.is_dir():
            continue
        name = path.relative_to(compiled).as_posix()
        owner = class_owner(name)
        data = path.read_bytes()
        require(name.endswith(".class") and owner in java and data.startswith(b"\xca\xfe\xba\xbe")
                and data[6:8] == b"\x00\x34", "unexpected_compiler_output")
        generated[name] = data
        result[java[owner][0]][name] = data
    require(all(binary + ".class" in generated for binary in java), "missing_compiler_output")
    for (module, name), (data, _) in resources.items():
        result[module][name] = data
    return result


def rewrite(original, destination, removed, new_entries):
    with zipfile.ZipFile(destination, "w", allowZip64=True) as result:
        result.comment = original.comment
        for entry in original.infolist():
            name = entry.filename
            if name in new_entries:
                result.writestr(copy.copy(entry), new_entries[name])
            elif name not in removed:
                with original.open(entry) as stream, result.open(copy.copy(entry), "w") as output:
                    shutil.copyfileobj(stream, output)
        for name in sorted(new_entries.keys() - set(original.namelist())):
            result.writestr(name, new_entries[name], compress_type=zipfile.ZIP_DEFLATED)


def verify_overlay(original, candidate, removed, replacements):
    base_entries = inventory(original)
    new_entries = inventory(candidate)
    require(candidate.testzip() is None and candidate.comment == original.comment, "zip_integrity")
    require(set(new_entries) == (set(base_entries) - removed) | set(replacements), "zip_inventory")
    for name, entry in new_entries.items():
        if name in base_entries:
            require(entry.compress_type == base_entries[name].compress_type, "entry_compression_changed")
        if name in replacements:
            require(digest(candidate, entry) == hashlib.sha256(replacements[name]).digest(), "replacement_digest")
        else:
            require(digest(candidate, entry) == digest(original, base_entries[name]), "unchanged_entry_digest")


def package(service, original, destination, java, resources, additions):
    jar_names = module_jars(service, inventory(original))
    removed = old_source_entries(original, "server", CLASSES, java, resources)
    replacements = {CLASSES + name: data for name, data in additions["server"].items()}
    nested_expectations = {}
    for module, name in jar_names.items():
        with zipfile.ZipFile(io.BytesIO(original.read(name))) as module_jar:
            owned = old_source_entries(module_jar, module, "", java, resources)
            if additions[module]:
                nested = io.BytesIO()
                rewrite(module_jar, nested, owned, additions[module])
                replacements[name] = nested.getvalue()
                nested_expectations[name] = (owned, additions[module])
    rewrite(original, destination, removed, replacements)
    with zipfile.ZipFile(destination) as candidate:
        verify_overlay(original, candidate, removed, replacements)
        require(digest(original, FASTJSON) == digest(candidate, FASTJSON), "fastjson_digest")
        require(module_jars(service, inventory(candidate)) == jar_names, "module_jar_identity")
        for name, (owned, updated) in nested_expectations.items():
            with zipfile.ZipFile(io.BytesIO(original.read(name))) as old, \
                    zipfile.ZipFile(io.BytesIO(candidate.read(name))) as new:
                verify_overlay(old, new, owned, updated)


def tool(files, pattern):
    matches = [path for path in files if re.fullmatch(pattern, path.name)]
    require(len(matches) == 1, "tool_inventory")
    return matches[0]


def test_suite(service, source, changed_tests, base_cp, tools, root):
    cp_files = sorted(tools.glob("*.jar"))
    require(all(path.is_file() and not path.is_symlink() for path in cp_files), "tool_path")
    tool(cp_files, r"junit-platform-console-standalone-[^/]+\.jar")
    spring = tool(base_cp, r"spring-core-[^/]+\.jar").name.removeprefix("spring-core-")
    tool(cp_files, re.escape("spring-test-" + spring))
    require(len([path for path in cp_files if path.name.startswith("spring-test-")]) == 1, "spring_test_version")
    lombok = tool(cp_files, r"lombok-[^/]+\.jar")

    test_root = source / f"tryfun-{service}-server/src/test/java"
    tests = set(changed_tests)
    for name in BASE_TESTS[service]:
        matches = list(test_root.rglob(name + ".java"))
        require(len(matches) == 1, "required_test_missing")
        tests.add(matches[0])
    selectors = []
    for path in sorted(tests):
        module_root = source / path.relative_to(source).parts[0] / "src/test/java"
        require(path.is_file() and path.resolve() == path, "unsafe_test_path")
        if re.search(r"(Test|Tests|TestCase)\.java$", path.name):
            selectors.append(path.relative_to(module_root).as_posix().removesuffix(".java").replace("/", "."))
    require(selectors and len(selectors) == len(set(selectors)), "test_selectors")
    test_classes = root / "test-classes"
    classpath = [*cp_files, *base_cp]
    javac(test_classes, classpath, tests, lombok, "test_compile")
    reports = root / "reports"
    result = subprocess.run(
        ["java", "-Djava.awt.headless=true", "-cp", os.pathsep.join(map(str, [test_classes, *classpath])),
         "org.junit.platform.console.ConsoleLauncher", "--disable-ansi-colors", "--details=none",
         "--reports-dir", str(reports), "--fail-if-no-tests", *[f"--select-class={name}" for name in selectors]],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, timeout=300)
    passed, attempted = 0, 0
    discovered = set()
    for report_file in sorted(reports.glob("TEST-*.xml")):
        suite = xml.parse(report_file).getroot()
        for case in suite.iter("testcase"):
            if case.find("skipped") is not None:
                continue
            attempted += 1
            discovered.add(case.get("classname"))
            failure = case.find("failure")
            error = case.find("error")
            if failure is not None or error is not None:
                report(f"test_run failed_test={attempted}")
            else:
                passed += 1
    require(result.returncode == 0 and attempted > 0 and passed == attempted
            and set(selectors) <= discovered, "test_run")
    report(f"test_run passed={passed}")


def run(args):
    require(args.jar.is_file() and not args.output.exists() and args.tools.is_dir(), "input_path")
    java_version = command(["java", "-version"], "java_version")
    javac_version = command(["javac", "-version"], "javac_version")
    require(re.search(rb'version "1\.8\.0', java_version) and javac_version.startswith(b"javac 1.8.0"),
            "jdk8_required")
    java, resources, tests = changes(args.service, args.source, args.baseline)
    lombok = tool(list(args.tools.glob("*.jar")), r"lombok-[^/]+\.jar")
    with tempfile.TemporaryDirectory(prefix=".verified-java-", dir=Path.cwd()) as temporary:
        root = Path(temporary)
        candidate = root / "candidate.jar"
        with zipfile.ZipFile(args.jar) as original:
            cp = boot_paths(original, root / "original")
            production = root / "production"
            javac(production, [*cp, lombok], [path for _, path, _ in java.values()], lombok, "source_compile")
            additions = compile_entries(production, java, resources)
            package(args.service, original, candidate, java, resources, additions)
        with zipfile.ZipFile(candidate) as overlay:
            verified_cp = boot_paths(overlay, root / "verified")
        test_suite(args.service, args.source, tests, verified_cp, args.tools, root)
        shutil.move(candidate, args.output)
    report("overlay verified")


def main():
    parser = QuietParser(description=__doc__)
    parser.add_argument("--service", choices=tuple(BASE_TESTS), required=True)
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--jar", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--tools", type=Path, required=True)
    try:
        run(parser.parse_args())
    except VerificationError as error:
        report(f"overlay failed stage={error}")
        return 1
    except subprocess.TimeoutExpired:
        report("overlay failed stage=timeout")
        return 1
    except (OSError, UnicodeError, ValueError, KeyError, zipfile.BadZipFile, xml.ParseError):
        report("overlay failed stage=input_or_archive")
        return 1
    except Exception:
        report("overlay failed stage=unexpected")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
