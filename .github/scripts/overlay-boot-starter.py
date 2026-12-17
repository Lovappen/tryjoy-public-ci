"""Apply the ControllerLogAspect fix to a pinned Spring Boot application archive."""

import argparse
import copy
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import traceback
from pathlib import Path
from zipfile import ZIP_STORED, BadZipFile, ZipFile


POM = "tryfun-app/pom.xml"
DTO_CLASS = "com/tryfun/app/bean/bo/signin/BindPhonePrecheckRequest.class"
DTO = "tryfun-app/src/main/java/" + DTO_CLASS.removesuffix(".class") + ".java"
DTO_FIELDS = ("pendingToken", "countryCode", "phoneNumber")
ORIGINAL = "BOOT-INF/lib/tryfun-spring-boot-starter-1.1.0.jar"
UPGRADED = "BOOT-INF/lib/tryfun-spring-boot-starter-1.1.2.jar"
ASPECT = "com/tryfun/web/servlet/ControllerLogAspect.class"
INDEXES = ("BOOT-INF/classpath.idx", "BOOT-INF/layers.idx")
BASE_STARTER_SHA256 = "7b02a82870bad1f532e26618dc9d248e7b8035d79bbad02db7b0608d875ebae3"
MANIFEST = "META-INF/MANIFEST.MF"
MAVEN_PROPERTIES = "META-INF/maven/com.tryfun/tryfun-spring-boot-starter/pom.properties"



class OverlayCheckError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise OverlayCheckError(message)


def git(source, *args):
    return subprocess.check_output(["git", *args], cwd=source)


def verify_candidate(source, baseline):
    require(re.fullmatch(r"[a-f0-9]{40}", baseline), "Expected a full baseline commit SHA")
    delta = git(source, "diff", "--name-status", "--no-renames", "-z", baseline, "HEAD")
    expected_delta = "".join(f"M\0{path}\0" for path in sorted((POM, DTO))).encode()
    require(delta == expected_delta, "Candidate must only modify the app POM and approved request")
    before = git(source, "show", f"{baseline}:{POM}")
    after = git(source, "show", f"HEAD:{POM}")
    dependency = (
        b"<groupId>com.tryfun</groupId>\n"
        b"            <artifactId>tryfun-spring-boot-starter</artifactId>\n"
        b"            <version>${build.version}</version>"
    )
    require(before.count(dependency) == 1, "Expected exactly one direct starter dependency")
    expected = before.replace(dependency, dependency.replace(b"${build.version}", b"1.1.2"))
    require(after == expected, "Candidate must only pin the direct starter dependency to 1.1.2")
    require(git(source, "rev-list", "--parents", f"{baseline}..HEAD").count(b"\n") == 2
            and git(source, "rev-parse", "HEAD~2").strip() == baseline.encode(),
            "Candidate must be two linear commits above the approved baseline")
    old_request = git(source, "show", f"{baseline}:{DTO}")
    new_request = git(source, "show", f"HEAD:{DTO}")
    json_ignore = b"import com.fasterxml.jackson.annotation.JsonIgnore;\n"
    require(old_request.count(json_ignore) == 1, "Expected request Jackson import")
    approved_request = old_request.replace(
        json_ignore, json_ignore + b"import com.fasterxml.jackson.annotation.JsonProperty;\n")
    for name in DTO_FIELDS:
        field = f"    private String {name};\n".encode()
        require(approved_request.count(field) == 1, "Expected one declaration per protected property")
        approved_request = approved_request.replace(
            field, b"    @JsonProperty(access = JsonProperty.Access.WRITE_ONLY)\n" + field)
    require(new_request == approved_request, "Request may only add write-only annotations")


def archive_entries(archive):
    names = archive.namelist()
    require(len(names) == len(set(names)), "Archive contains duplicate entries")
    require(not any(re.fullmatch(r"META-INF/(?:[^/]+\.(?:SF|RSA|DSA|EC)|SIG-[^/]+)", name, re.I)
                    for name in names), "Cannot overlay a signed archive")
    require(not any(entry.flag_bits & 1 for entry in archive.infolist()),
            "Cannot overlay an encrypted archive")
    return names


def digest(archive, entry):
    with archive.open(entry) as stream:
        return hashlib.file_digest(stream, "sha256").digest()


def write_archive(original, output, changes):
    with ZipFile(output, "w") as result:
        result.comment = original.comment
        for entry in original.infolist():
            destination, replacement = changes.get(entry.filename, (entry.filename, None))
            metadata = copy.copy(entry)
            metadata.filename = destination
            with result.open(metadata, "w") as target:
                if isinstance(replacement, bytes):
                    target.write(replacement)
                elif replacement is not None:
                    with replacement.open("rb") as stream:
                        shutil.copyfileobj(stream, target)
                else:
                    with original.open(entry) as stream:
                        shutil.copyfileobj(stream, target)

    with ZipFile(output) as result:
        expected_names = [changes.get(name, (name, None))[0] for name in original.namelist()]
        require(archive_entries(result) == expected_names, "Archive layout or entry order changed")
        require(result.comment == original.comment, "Archive comment changed")
        for entry in original.infolist():
            name, replacement = changes.get(entry.filename, (entry.filename, None))
            require(result.getinfo(name).compress_type == entry.compress_type,
                    "Archive compression mode changed")
            if isinstance(replacement, bytes):
                expected = hashlib.sha256(replacement).digest()
            elif replacement is not None:
                with replacement.open("rb") as stream:
                    expected = hashlib.file_digest(stream, "sha256").digest()
            else:
                expected = digest(original, entry)
            require(digest(result, name) == expected, "Archive content differs from the allowed overlay")


def javap(jar, *options, class_name=None):
    binary_name = (class_name or ASPECT).removesuffix(".class").replace("/", ".")
    return subprocess.check_output(
        ["javap", "-classpath", str(jar), *options, binary_name],
        text=True,
    ).splitlines()


def class_view(jar, name):
    """Compare instructions, signatures, access flags, annotations and bootstrap methods."""
    lines = javap(jar, "-private", "-verbose", class_name=name)
    body = lines.index("{")
    declarations = [
        re.sub(r"#\d+", "#", line.partition("//")[0]).strip() + line.partition("//")[2].strip()
        for line in lines[:body]
        if re.match(r"  (?:minor version:|major version:|flags:|this_class:|super_class:)", line)
    ]
    debug_indent = None
    for line in lines[body:]:
        text = line.strip()
        if not text:
            continue
        indent = len(line) - len(line.lstrip())
        if debug_indent is not None and indent > debug_indent:
            continue
        debug_indent = None
        if text in {"LineNumberTable:", "LocalVariableTable:", "LocalVariableTypeTable:"}:
            debug_indent = indent
            continue
        # javap prints annotations first as constant-pool encodings and then as
        # decoded types and values. Only the decoded representation is stable.
        if re.fullmatch(r"\d+: #\d+\(.*\)", text):
            continue
        if re.match(r"(?:value|[A-Za-z_$][\w$]*)=", text):
            declarations.append(text)
            continue
        operands, separator, resolved = text.partition("//")
        declarations.append(" ".join(re.sub(r"#\d+", "#", operands).split())
                            + separator + resolved.strip())
    return declarations


def manifest_view(archive):
    contents = archive.read(MANIFEST).decode("utf-8").replace("\r\n", "\n")
    build_metadata = ("Created-By: ", "Build-Jdk-Spec: ", "Java-Version: ")
    return tuple(line for line in contents.splitlines() if not line.startswith(build_metadata))


def verify_unchanged_starter_content(old_jar, starter_jar, old, starter):
    old_files = {entry.filename for entry in old.infolist() if not entry.is_dir()}
    new_files = {entry.filename for entry in starter.infolist() if not entry.is_dir()}
    require(old_files == new_files, "Starter class or resource entries changed")
    maven_metadata = {MAVEN_PROPERTIES, MAVEN_PROPERTIES.replace("pom.properties", "pom.xml")}
    for name in sorted(old_files - {ASPECT, MANIFEST} - maven_metadata):
        if digest(old, name) == digest(starter, name):
            continue
        require(name.endswith(".class") and class_view(old_jar, name) == class_view(starter_jar, name),
                f"Starter changed content outside ControllerLogAspect: {name}")
    require(manifest_view(old) == manifest_view(starter), "Starter runtime manifest attributes changed")


def verify_fix(old_jar, starter_jar, old, starter):
    require(ASPECT in archive_entries(old), "The base starter has no controller logging aspect")
    require(ASPECT in archive_entries(starter), "The 1.1.2 starter has no controller logging aspect")
    require(not any(name.startswith(("BOOT-INF/", "META-INF/versions/")) for name in starter.namelist()),
            "Expected a plain starter JAR with no versioned classes")
    properties = starter.read(MAVEN_PROPERTIES).splitlines()
    require({b"groupId=com.tryfun", b"artifactId=tryfun-spring-boot-starter", b"version=1.1.2"}
            <= set(properties), "Replacement does not identify itself as the 1.1.2 starter")
    old_class = old.read(ASPECT)
    new_class = starter.read(ASPECT)
    require(old_class[:4] == new_class[:4] == b"\xca\xfe\xba\xbe", "Invalid aspect bytecode")
    require(old_class[4:8] == new_class[4:8] == b"\x00\x00\x004",
            "The old and fixed aspects must both target Java 8")
    require(javap(old_jar, "-protected", "-s") == javap(starter_jar, "-protected", "-s"),
            "ControllerLogAspect JVM signatures changed")
    bytecode = "\n".join(javap(starter_jar, "-private", "-c"))
    require("private boolean shouldSkipArg(java.lang.Object);" in bytecode
            and "Method shouldSkipArg:(Ljava/lang/Object;)Z" in bytecode
            and "class org/springframework/validation/Errors" in bytecode,
            "Replacement does not contain the framework argument filter")


def compile_and_verify_request(source, original, scratch, lombok):
    require(lombok.is_file(), "Missing explicitly provisioned Lombok processor")
    require(subprocess.check_output(["javac", "-version"], stderr=subprocess.STDOUT)
            .startswith(b"javac 1.8."), "The application overlay must be compiled with JDK 8")
    classes = scratch / "BOOT-INF/classes"
    libraries = []
    for entry in original.infolist():
        name = entry.filename
        if entry.is_dir() or not name.startswith(("BOOT-INF/classes/", "BOOT-INF/lib/")):
            continue
        require(".." not in name.split("/") and "\\" not in name, "Unsafe application archive entry")
        path = Path(original.extract(entry, scratch))
        if name.startswith("BOOT-INF/lib/") and name.endswith(".jar"):
            libraries.append(str(path))

    compiled = scratch / "compiled"
    compiled.mkdir()
    dependencies = ":".join([str(classes), *libraries])
    classpath = dependencies + ":" + str(lombok)
    fixed_source = scratch / Path(DTO).name
    fixed_source.write_bytes(git(source, "show", f"HEAD:{DTO}"))
    subprocess.run([
        "javac", "-parameters", "-encoding", "UTF-8",
        "-classpath", classpath, "-processorpath", str(lombok),
        "-processor", "lombok.launch.AnnotationProcessorHider$AnnotationProcessor",
        "-d", str(compiled), str(fixed_source),
    ], check=True)
    require({path.relative_to(compiled).as_posix() for path in compiled.rglob("*.class")}
            == {DTO_CLASS}, "Compilation output must contain only the approved request class")
    require(javap(classes, "-public", "-s", class_name=DTO_CLASS)
            == javap(compiled, "-public", "-s", class_name=DTO_CLASS),
            "Recompiled request changed its public JVM signatures")

    # Use the application's mapper and a synthetic payload; no service calls are made.
    probe = scratch / "RequestRedactionProbe.java"
    probe.write_text("""
import com.fasterxml.jackson.databind.ObjectMapper;
import com.tryfun.specs.JsonFactory;

public final class RequestRedactionProbe {
    public static void main(String[] args) throws Exception {
        Class<?> requestType = Class.forName(args[0]);
        ObjectMapper mapper = JsonFactory.Jackson.build();
        StringBuilder json = new StringBuilder("{");
        for (int i = 1; i < args.length; i++) {
            if (i > 1) {
                json.append(',');
            }
            json.append('"').append(args[i]).append("\\":\\"synthetic-").append(i).append('"');
        }
        Object request = mapper.readValue(json.append('}').toString(), requestType);
        for (int i = 1; i < args.length; i++) {
            String field = args[i];
            String accessor = "get" + Character.toUpperCase(field.charAt(0)) + field.substring(1);
            if (!("synthetic-" + i).equals(requestType.getMethod(accessor).invoke(request))) {
                throw new AssertionError("A write-only request property did not bind");
            }
        }
        if (!"{}".equals(mapper.writeValueAsString(request))) {
            throw new AssertionError("A protected request property remained serializable");
        }
    }
}
""", encoding="utf-8")
    subprocess.run(["javac", "-proc:none", "-encoding", "UTF-8", "-classpath", dependencies,
                    "-d", str(scratch), str(probe)], check=True)
    binary_name = DTO_CLASS.removesuffix(".class").replace("/", ".")
    subprocess.run(["java", "-cp", f"{compiled}:{scratch}:{dependencies}", "RequestRedactionProbe",
                    binary_name, *DTO_FIELDS], check=True)
    return compiled / DTO_CLASS


def overlay(base_jar, output, starter_jar, source, lombok):
    with tempfile.TemporaryDirectory(dir=output.parent) as workdir:
        scratch = Path(workdir)
        old_jar = scratch / "old.jar"
        candidate = scratch / "candidate.jar"
        with ZipFile(base_jar) as original, ZipFile(starter_jar) as starter:
            names = archive_entries(original)
            require(original.infolist() and original.infolist()[0].header_offset == 0,
                    "Cannot overlay an archive with a launcher preamble")
            boot_starters = [name for name in names if re.fullmatch(
                r"BOOT-INF/lib/tryfun-spring-boot-starter-[0-9][^/]*\.jar", name)]
            require(boot_starters == [ORIGINAL], "Expected only the pinned 1.1.0 nested starter")
            core = [name for name in names if re.fullmatch(
                r"BOOT-INF/lib/tryfun-metapower-core-[^/]+\.jar", name)]
            require(len(core) == 1, "Expected exactly one metapower core library")
            require(all(original.getinfo(name).compress_type == ZIP_STORED for name in names
                        if name.startswith("BOOT-INF/lib/") and name.endswith(".jar")),
                    "Spring Boot nested libraries must be stored without compression")
            require(f"BOOT-INF/classes/{ASPECT}" not in names, "An application class shadows the starter")
            require(all(index in names for index in INDEXES), "Expected both Spring Boot indexes")
            require(digest(original, ORIGINAL).hex() == BASE_STARTER_SHA256,
                    "Nested starter differs from the starter measured in both environments")
            with original.open(ORIGINAL) as stream, old_jar.open("wb") as target:
                shutil.copyfileobj(stream, target)
            with ZipFile(old_jar) as old:
                verify_fix(old_jar, starter_jar, old, starter)
                verify_unchanged_starter_content(old_jar, starter_jar, old, starter)
            dto_entry = "BOOT-INF/classes/" + DTO_CLASS
            require(dto_entry in names, "The baseline application has no approved request class")
            fixed_request = compile_and_verify_request(source, original, scratch, lombok)
            changes = {ORIGINAL: (UPGRADED, starter_jar), dto_entry: (dto_entry, fixed_request)}
            for index in INDEXES:
                contents = original.read(index)
                token = ORIGINAL.encode()
                require(contents.count(token) <= 1 and UPGRADED.encode() not in contents,
                        "Ambiguous starter entry in a Spring Boot index")
                if index.endswith("classpath.idx"):
                    require(contents.count(token) == 1, "Starter missing from Spring Boot classpath index")
                if token in contents:
                    require(b'- "' + token + b'"' in contents, "Invalid Spring Boot index entry")
                    changes[index] = (index, contents.replace(token, UPGRADED.encode()))
            write_archive(original, candidate, changes)
        candidate.replace(output)
    print("Verified Spring Boot starter overlay")


def report_failure(error):
    # Traceback source text and exception messages may contain private data.
    # Emit only static Python helper names and locations from this script.
    kinds = {
        OverlayCheckError: "check",
        subprocess.CalledProcessError: "subprocess",
        FileNotFoundError: "file-not-found",
        PermissionError: "permission",
        BadZipFile: "zip-format",
        KeyError: "missing-key",
        UnicodeError: "encoding",
        ValueError: "value",
        OSError: "io",
    }
    kind = next((label for exception_type, label in kinds.items()
                 if isinstance(error, exception_type)), "unexpected")
    helpers = {
        "main", "overlay", "verify_candidate", "archive_entries", "digest",
        "write_archive", "verify_fix", "javap", "class_view", "manifest_view",
        "verify_unchanged_starter_content", "compile_and_verify_request", "git",
    }
    locations = [
        f"{frame.f_code.co_name}@{line}"
        for frame, line in traceback.walk_tb(error.__traceback__)
        if frame.f_code.co_filename == __file__ and frame.f_code.co_name in helpers
    ]
    message = f"::error::Starter overlay {kind} at {'/'.join(locations) or 'entrypoint'}\n"
    try:
        os.write(3, message.encode("ascii"))
    except OSError:
        raise SystemExit(1) from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--base-jar", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--starter-jar", type=Path, required=True)
    parser.add_argument("--lombok-jar", type=Path, required=True)
    args = parser.parse_args()
    verify_candidate(args.source, args.baseline)
    require(args.output.resolve() not in {args.base_jar.resolve(), args.starter_jar.resolve()},
            "Output must be distinct from both input archives")
    overlay(args.base_jar, args.output, args.starter_jar.resolve(), args.source, args.lombok_jar.resolve())


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        report_failure(error)
        raise SystemExit(1) from None
