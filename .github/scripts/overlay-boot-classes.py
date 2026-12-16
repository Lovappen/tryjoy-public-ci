"""Compile approved Java sources against, and replace classes in, a Spring Boot jar."""

import argparse
import hashlib
import re
import subprocess
import tempfile
import zipfile
from pathlib import Path


CLASSES = "BOOT-INF/classes/"
LIBRARIES = "BOOT-INF/lib/"
JAVA_PREFIX = "tryfun-app/src/main/java/"
TEST_PREFIX = "tryfun-app/src/test/java/"


def digest(archive, name):
    with archive.open(name) as entry:
        return hashlib.file_digest(entry, "sha256").hexdigest()


def validate_sources(source, baseline, approved_paths):
    subprocess.run(
        ["git", "merge-base", "--is-ancestor", baseline, "HEAD"], cwd=source, check=True
    )
    changed = subprocess.check_output(
        ["git", "diff", "--name-status", "--no-renames", "-z", baseline, "HEAD"], cwd=source
    ).decode().split("\0")
    changes = dict(zip(changed[1::2], changed[:-1:2]))
    assert changes and set(changes) <= set(approved_paths)
    assert set(changes.values()) <= {"A", "M"}
    sources = []
    for name in changes:
        assert re.fullmatch(
            r"tryfun-app/src/(main|test)/java/(?:[A-Za-z0-9_]+/)+[A-Za-z0-9_]+\.java", name
        )
        path = source / name
        assert path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(source)
        if name.startswith(JAVA_PREFIX):
            sources.append(path)
        else:
            assert name.startswith(TEST_PREFIX)
    assert sources
    return sorted(sources)


def overlay(base_jar, output, source, java_sources, expected_core_digest):
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        compiled = root / "compiled"
        compiled.mkdir()
        owned_names = {
            path.relative_to(source / JAVA_PREFIX).with_suffix("").as_posix() for path in java_sources
        }

        def is_owned(entry):
            if not entry.startswith(CLASSES) or not entry.endswith(".class"):
                return False
            class_name = entry.removeprefix(CLASSES).removesuffix(".class")
            return class_name.split("$", maxsplit=1)[0] in owned_names

        with zipfile.ZipFile(base_jar) as original:
            names = original.namelist()
            assert len(names) == len(set(names))
            assert not any(re.fullmatch(r"META-INF/[^/]+\.(SF|[RD]SA|EC)", name, re.I) for name in names)
            core = [name for name in names if re.fullmatch(r"BOOT-INF/lib/tryfun-metapower-core-[^/]+\.jar", name)]
            assert len(core) == 1 and digest(original, core[0]) == expected_core_digest
            libraries = []
            for entry in original.infolist():
                if not entry.is_dir() and entry.filename.startswith((CLASSES, LIBRARIES)):
                    assert ".." not in entry.filename.split("/")
                    original.extract(entry, root)
                    if entry.filename.startswith(LIBRARIES):
                        assert entry.compress_type == zipfile.ZIP_STORED
                        libraries.append(str(root / entry.filename))

            classpath = ":".join([str(root / CLASSES), *libraries])
            subprocess.run(
                ["javac", "-proc:none", "-parameters", "-g", "-encoding", "UTF-8",
                 "-classpath", classpath,
                 "-d", str(compiled), *map(str, java_sources)],
                check=True,
            )
            generated = {
                CLASSES + path.relative_to(compiled).as_posix(): path
                for path in compiled.rglob("*.class")
            }
            assert generated and all(is_owned(name) for name in generated)
            assert all(CLASSES + name + ".class" in generated for name in owned_names)
            preserved = [entry for entry in original.infolist() if not is_owned(entry.filename)]
            with zipfile.ZipFile(output, "w") as result:
                result.comment = original.comment
                for entry in preserved:
                    result.writestr(entry, original.read(entry))
                for name, path in sorted(generated.items()):
                    result.write(path, name, compress_type=zipfile.ZIP_DEFLATED)

            with zipfile.ZipFile(output) as result:
                assert result.testzip() is None
                assert set(result.namelist()) == {entry.filename for entry in preserved} | set(generated)
                with zipfile.ZipFile(base_jar) as untouched:
                    for entry in preserved:
                        name = entry.filename
                        assert result.getinfo(name).compress_type == untouched.getinfo(name).compress_type
                        assert digest(result, name) == digest(untouched, name)
                assert digest(result, core[0]) == expected_core_digest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--base-jar", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--core-sha256", required=True)
    parser.add_argument("--allowed-paths", required=True)
    args = parser.parse_args()
    sources = validate_sources(args.source, args.baseline, args.allowed_paths.split())
    overlay(args.base_jar, args.output, args.source, sources, args.core_sha256)
