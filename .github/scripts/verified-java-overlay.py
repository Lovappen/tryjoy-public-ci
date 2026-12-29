#!/usr/bin/env python3
"""Build and verify a Java-only Spring Boot overlay inside a private runner directory."""

import argparse
import copy
import hashlib
import io
import os
import re
import shutil
import stat
import struct
import subprocess
import tempfile
import xml.etree.ElementTree as xml
import zipfile
from pathlib import Path


CLASSES = "BOOT-INF/classes/"
LIBRARIES = "BOOT-INF/lib/"
FASTJSON = LIBRARIES + "fastjson-1.2.84.jar"
MODULES = ("common", "pojo", "server")
SIMPLE_TEST = re.compile(rb"[A-Za-z_][A-Za-z_0-9]{0,127}")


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


def command(arguments, phase, cwd=None, timeout=300, compiler_sources=()):
    result = subprocess.run(arguments, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            timeout=timeout, check=False)
    if result.returncode:
        if compiler_sources:
            source_numbers = {os.fsencode(path): number for number, path in enumerate(compiler_sources, 1)}
            lines = re.findall(rb"(?m)^([^\r\n]+\.java):([1-9][0-9]{0,6}):\s+(?:error|warning):", result.stdout)
            for path, line in list(dict.fromkeys(lines))[:40]:
                if path in source_numbers:
                    report(f"{phase} file={source_numbers[path]} line={int(line)}")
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
        if service == "app" and re.fullmatch(r"doc/dlc-order-audit[A-Za-z0-9._-]*", name):
            continue
        require(status in ("A", "M"), "unsupported_change")
        if service == "app":
            prefix = "tryfun-app/src/"
            require(name.startswith(prefix), "unsupported_module")
            module, relative = "server", name.removeprefix(prefix)
        else:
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
                require(not re.search(rb"(?:\borg\.mapstruct\.|@(?:[\w.]+\.)?ConfigurationProperties\b)", blob),
                        "unsupported_processor")
                java[binary] = (module, path, status)
            continue
        if service == "app":
            require(relative == "main/resources/log4j2.xml", "unsupported_file")
            resource = "log4j2.xml"
        else:
            mapper_match = mapper_pattern.fullmatch(relative)
            require(mapper_match, "unsupported_file")
            resource = mapper_match.group(1)
        key = module, resource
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
        require(not any(re.fullmatch(r"META-INF/(?:[^/]+\.(?:SF|[RD]SA|EC)|SIG-[^/]+)", name, re.I)
                        for name in entries), "signed_overlay_target")
    return entries


def module_jars(service, entries):
    if service == "app":
        return {}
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


def javac(output, cp, sources, lombok, phase, sourcepath=()):
    output.mkdir()
    if not sources:
        return
    processor = ["-proc:none"]
    if lombok:
        processor = ["-processorpath", str(lombok),
                     "-processor", "lombok.launch.AnnotationProcessorHider$AnnotationProcessor"]
    numbered_sources = sorted(sources)
    command(["javac", "-parameters", "-g", "-encoding", "UTF-8",
             "-implicit:class" if sourcepath else "-implicit:none", "-sourcepath", os.pathsep.join(map(str, sourcepath)),
             *processor, "-classpath", os.pathsep.join(map(str, cp)), "-d", str(output),
             *map(str, numbered_sources)], phase, compiler_sources=numbered_sources)


def javap_members(cp, classes):
    if not classes:
        return {}
    output = command(["javap", "-p", "-constants", "-s", "-classpath", os.pathsep.join(map(str, cp)),
                      *sorted(classes)], "binary_compatibility")
    result = {}
    for line in output.splitlines():
        header = re.fullmatch(rb"(?=\S).*?\b(?:class|interface|enum) ([\w.$]+).* \{", line)
        if header:
            name = header[1].decode("ascii")
            require(name in classes and name not in result, "binary_compatibility")
            members = {}
            result[name] = line, members
            declaration = None
        elif line.strip().startswith(b"descriptor: "):
            require(declaration is not None, "binary_compatibility")
            if (not declaration.startswith(b"private ")
                    and not re.search(rb"\baccess\$[0-9]+\(", declaration)):
                members[declaration] = line
        elif line.startswith(b"  ") and not line.startswith(b"   ") and line.endswith(b";"):
            declaration = line.strip()
        elif line == b"}":
            declaration = None
    require(set(result) == classes, "binary_compatibility")
    return result


def class_hierarchy(stream):
    require(stream.read(4) == b"\xca\xfe\xba\xbe", "binary_compatibility")
    stream.read(4)

    def read_short():
        return struct.unpack(">H", stream.read(2))[0]

    count = read_short()
    pool = [None]
    sizes = {3: 4, 4: 4, 5: 8, 6: 8, 8: 2, 9: 4, 10: 4, 11: 4, 12: 4,
             15: 3, 16: 2, 17: 4, 18: 4, 19: 2, 20: 2}
    while len(pool) < count:
        tag = stream.read(1)[0]
        if tag == 1:
            pool.append(stream.read(read_short()))
        elif tag == 7:
            pool.append(read_short())
        else:
            stream.read(sizes[tag])
            pool.append(None)
            if tag in (5, 6):
                pool.append(None)
    flags, name, parent = read_short(), read_short(), read_short()
    ancestors = [read_short() for _ in range(read_short())]
    if parent:
        ancestors.append(parent)
    return pool[pool[name]], flags, [pool[pool[index]] for index in ancestors]


def verify_implementations(cp, new_classpath, changed, old_api, new_api):
    contracts = {}
    for owner, (_, new_members) in new_api.items():
        additions = {declaration for declaration in new_members.keys() - old_api[owner][1].keys()
                     if b"abstract " in declaration.split(b"(", 1)[0]}
        if additions:
            verbose = command(["javap", "-v", "-classpath", os.pathsep.join(map(str, new_classpath)), owner],
                              "binary_compatibility")
            if b"Lorg/apache/ibatis/annotations/Mapper;" not in verbose:
                contracts[owner.encode().replace(b".", b"/")] = additions
    if not contracts:
        return

    hierarchy = {}
    for path in cp:
        if path.is_dir():
            for entry in path.rglob("*.class"):
                with entry.open("rb") as stream:
                    name, flags, super_types = class_hierarchy(stream)
                hierarchy.setdefault(name, (flags, super_types))
        else:
            with zipfile.ZipFile(path) as archive:
                for entry in archive.infolist():
                    if (entry.filename.endswith(".class") and not entry.filename.startswith("META-INF/")
                            and entry.filename != "module-info.class"):
                        with archive.open(entry) as stream:
                            name, flags, super_types = class_hierarchy(stream)
                        hierarchy.setdefault(name, (flags, super_types))

    for owner, (flags, super_types) in hierarchy.items():
        if flags & 0x0600:
            continue
        pending = list(super_types)
        visited = set()
        while pending:
            parent = pending.pop()
            if parent in visited:
                continue
            visited.add(parent)
            if parent in contracts:
                require(owner.decode("ascii") in changed, "binary_compatibility")
            if parent in hierarchy:
                pending.extend(hierarchy[parent][1])


def verify_binary_compatibility(service, original, cp, compiled, java):
    classes = set()
    jars = module_jars(service, inventory(original))
    owners = [(original, CLASSES, "server")]
    try:
        for module, name in jars.items():
            owners.append((zipfile.ZipFile(io.BytesIO(original.read(name))), "", module))
        for archive, prefix, module in owners:
            for name in old_source_entries(archive, module, prefix, java, {}):
                relative = name.removeprefix(prefix)
                if re.search(r"\$[0-9]", relative):
                    continue
                require((compiled / relative).is_file(), "binary_compatibility")
                classes.add(relative.removesuffix(".class").replace("/", "."))
    finally:
        for archive, _, _ in owners[1:]:
            archive.close()
    new_classpath = [compiled, *cp]
    old_api = javap_members(cp, classes)
    new_api = javap_members(new_classpath, classes)
    for name, (header, members) in old_api.items():
        new_header, new_members = new_api[name]
        if header != new_header or not members.items() <= new_members.items():
            owner = name.split("$", 1)[0].replace(".", "/")
            position = sorted(java).index(owner) + 1 if owner in java else 0
            missing = len(members.items() - new_members.items())
            report(f"abi_failure file={position} header={int(header != new_header)} members={missing}")
            raise VerificationError("binary_compatibility")
    changed = {path.relative_to(compiled).as_posix().removesuffix(".class") for path in compiled.rglob("*.class")}
    verify_implementations(cp, new_classpath, changed, old_api, new_api)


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
            metadata = copy.copy(entry)
            if name in new_entries:
                result.writestr(metadata, new_entries[name])
            elif name not in removed:
                with original.open(entry) as stream, result.open(metadata, "w") as output:
                    shutil.copyfileobj(stream, output)
            metadata.external_attr = entry.external_attr
        for name in sorted(new_entries.keys() - set(original.namelist())):
            method = zipfile.ZIP_STORED if name.endswith("/") else zipfile.ZIP_DEFLATED
            result.writestr(name, new_entries[name], compress_type=method)


def add_parent_entries(archive, new_entries):
    existing = set(archive.namelist())
    for name in list(new_entries):
        pieces = name.split("/")
        for end in range(1, len(pieces)):
            directory = "/".join(pieces[:end]) + "/"
            if directory not in existing:
                new_entries[directory] = b""


def verify_overlay(original, candidate, removed, replacements):
    base_entries = inventory(original)
    new_entries = inventory(candidate)
    require(candidate.testzip() is None and candidate.comment == original.comment, "zip_integrity")
    require(set(new_entries) == (set(base_entries) - removed) | set(replacements), "zip_inventory")
    for name, entry in new_entries.items():
        if name in base_entries:
            fields = ("date_time", "compress_type", "comment", "extra", "create_system", "create_version",
                      "extract_version", "internal_attr", "external_attr")
            require(all(getattr(entry, field) == getattr(base_entries[name], field) for field in fields),
                    "archive_entry_metadata")
        if name in replacements:
            require(digest(candidate, entry) == hashlib.sha256(replacements[name]).digest(), "replacement_digest")
        else:
            require(digest(candidate, entry) == digest(original, base_entries[name]), "unchanged_entry_digest")


def package(service, original, destination, java, resources, additions):
    jar_names = module_jars(service, inventory(original))
    removed = old_source_entries(original, "server", CLASSES, java, resources)
    replacements = {CLASSES + name: data for name, data in additions["server"].items()}
    add_parent_entries(original, replacements)
    nested_expectations = {}
    for module, name in jar_names.items():
        with zipfile.ZipFile(io.BytesIO(original.read(name))) as module_jar:
            owned = old_source_entries(module_jar, module, "", java, resources)
            if additions[module]:
                add_parent_entries(module_jar, additions[module])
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


def test_diagnostic(case, problem, selectors):
    # Never publish arbitrary test names, messages, source, stack traces or assertion operands.
    owner = (case.get("classname") or "").split("$", 1)[0]
    number = selectors.index(owner) + 1 if owner in selectors else 0
    data = (problem.get("type") or "") + "\n" + (problem.text or "")[:32768]
    kinds = ("UnnecessaryStubbingException", "PotentialStubbingProblem", "InvalidUseOfMatchersException",
             "WantedButNotInvoked", "TooManyActualInvocations", "NoInteractionsWanted", "ArgumentsAreDifferent",
             "NoClassDefFoundError", "ClassNotFoundException", "NoSuchMethodError", "IllegalAccessError",
             "NullPointerException", "ClassCastException", "IllegalArgumentException", "IllegalStateException",
             "UnsupportedOperationException", "UnfinishedStubbingException", "MockitoException",
             "ExceptionInInitializerError", "AssertionFailedError", "AssertionError", "BizException")
    code = next((i for i, kind in enumerate(kinds, 1) if kind in data), 0)
    location = 0
    if number:
        filename = owner.split(".")[-1] + ".java"
        found = re.search(r"\(" + re.escape(filename) + r":([1-9][0-9]{0,5})\)", data)
        if found:
            location = int(found[1])
    report(f"test_failure suite={number} line={location} code={code}")


def test_suite(service, source, changed_tests, base_cp, tools, root, approvals):
    cp_files = sorted(tools.glob("*.jar"))
    require(all(path.is_file() and not path.is_symlink() for path in cp_files), "tool_path")
    tool(cp_files, r"junit-platform-console-standalone-[^/]+\.jar")
    spring = tool(base_cp, r"spring-core-[^/]+\.jar").name.removeprefix("spring-core-")
    tool(cp_files, re.escape("spring-test-" + spring))
    require(len([path for path in cp_files if path.name.startswith("spring-test-")]) == 1, "spring_test_version")
    lombok = tool(cp_files, r"lombok-[^/]+\.jar")

    require(stat.S_ISREG(approvals.lstat().st_mode) and approvals.stat().st_size <= 8192, "test_approvals")
    names = approvals.read_bytes().splitlines()
    require(0 < len(names) <= 100 and all(SIMPLE_TEST.fullmatch(name) for name in names)
            and len(set(names)) == len(names), "test_approvals")
    module_roots = ([source / "tryfun-app/src/test"] if service == "app"
                    else [source / f"tryfun-{service}-{name}/src/test" for name in reversed(MODULES)])
    test_sources = [root / "java" for root in module_roots if (root / "java").is_dir()]
    test_resources = [root / "resources" for root in module_roots if (root / "resources").is_dir()]
    require(all(path.resolve() == path and not any(entry.is_symlink() for entry in path.rglob("*"))
                for path in [*test_sources, *test_resources]), "unsafe_test_path")
    tests = set()
    selectors = []
    for name in names:
        matches = [(path, test_root) for test_root in test_sources
                   for path in test_root.rglob(name.decode("ascii") + ".java")]
        require(len(matches) == 1, "required_test_missing")
        path, test_root = matches[0]
        require(path.is_file() and path.resolve() == path, "unsafe_test_path")
        tests.add(path)
        selectors.append(path.relative_to(test_root).as_posix().removesuffix(".java").replace("/", "."))
    require(all(path in tests or not re.search(r"(?:Test|Tests|TestCase)\.java$", path.name)
                for path in changed_tests), "test_approvals")
    require(selectors and len(selectors) == len(set(selectors)), "test_selectors")
    test_classes = root / "test-classes"
    classpath = [*base_cp, *cp_files]
    javac(test_classes, classpath, tests | changed_tests, lombok, "test_compile", test_sources)
    reports = root / "reports"
    result = subprocess.run(
        ["java", "-Djava.awt.headless=true", "-cp",
         os.pathsep.join(map(str, [test_classes, *test_resources, *classpath])),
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
            discovered.add((case.get("classname") or "").split("$", 1)[0])
            failure = case.find("failure")
            error = case.find("error")
            if failure is not None or error is not None:
                report(f"test_run failed_test={attempted}")
                test_diagnostic(case, failure if failure is not None else error, selectors)
            else:
                passed += 1
    require(result.returncode == 0 and attempted > 0 and passed == attempted
            and set(selectors) <= discovered, "test_run")
    report(f"test_run passed={passed}")


def regular_digest(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size > 0, "candidate_digest")
        return hashlib.file_digest(stream, "sha256").digest()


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
            verify_binary_compatibility(args.service, original, cp, production, java)
            package(args.service, original, candidate, java, resources, additions)
        before_tests = regular_digest(candidate)
        report(f"overlay_digest={before_tests.hex()}")
        with zipfile.ZipFile(candidate) as overlay:
            verified_cp = boot_paths(overlay, root / "verified")
        test_suite(args.service, args.source, tests, verified_cp, args.tools, root, args.approved_tests)
        require(regular_digest(candidate) == before_tests and not args.output.exists(), "candidate_digest")
        shutil.move(candidate, args.output)
        require(regular_digest(args.output) == before_tests, "candidate_digest")
    report("overlay verified")


def main():
    parser = QuietParser(description=__doc__)
    parser.add_argument("--service", choices=("admin", "game", "app"), required=True)
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--jar", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--tools", type=Path, required=True)
    parser.add_argument("--approved-tests", type=Path, required=True)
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
