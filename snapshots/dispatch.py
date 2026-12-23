#!/usr/bin/env python3
"""Local 5-minute pre-signed snapshot dispatcher and CI extractor for tryjoy-public-ci."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

CI_REPO = "Lovappen/tryjoy-public-ci"

TARGETS = {
    "activity-landing-pages": {
        "repository": "Lovappen/activity-landing-pages",
        "workflow": "verify-activity-landing-pages.yml",
        "prefix": "ALP_",
        "profiles": ("all", "validate-skins", "quick", "format", "test", "build"),
        "default_profile": "all",
    },
    "admin": {
        "repository": "Lovappen/admin",
        "workflow": "verify-admin.yml",
        "prefix": "ADMIN_",
        "profiles": ("lint", "typecheck", "full"),
        "default_profile": "lint",
    },
}

SHA_SUFFIX = "SOURCE_SHA"
URL_SUFFIX = "SOURCE_SNAPSHOT_URL"

SHA_PATTERN = re.compile(r"[0-9a-f]{40}")
SECRET_PREFIX_PATTERN = re.compile(r"[A-Z0-9_]*")
ACTIVITY_NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
ENV_NAME_PATTERN = re.compile(r"[A-Za-z0-9_-]+")


class SnapshotError(ValueError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def validate_sha(value: str) -> str:
    if not isinstance(value, str) or not SHA_PATTERN.fullmatch(value.strip()):
        raise SnapshotError("Source commit must be a 40-character lowercase hex SHA.")
    return value.strip()


def validate_secret_prefix(secret_prefix: str) -> str:
    if not isinstance(secret_prefix, str) or not SECRET_PREFIX_PATTERN.fullmatch(secret_prefix):
        raise SnapshotError("Secret prefix is invalid.")
    return secret_prefix


def validate_activity_name(activity: str) -> str:
    if not isinstance(activity, str) or not ACTIVITY_NAME_PATTERN.fullmatch(activity):
        raise SnapshotError("Activity name is invalid.")
    return activity


def validate_url(url: str, repository: str, pin: str) -> None:
    if not url or any(ord(ch) < 33 or ord(ch) == 127 for ch in url):
        raise SnapshotError("Source snapshot URL is missing or malformed.")
    parsed = urlsplit(url)
    accepted_paths = {
        f"/{repository}/{mode}/{pin}".lower() for mode in ("legacy.tar.gz", "tar.gz")
    }
    if (
        parsed.scheme != "https"
        or parsed.netloc != "codeload.github.com"
        or parsed.path.lower() not in accepted_paths
        or parsed.fragment
    ):
        raise SnapshotError("Source snapshot URL does not match the pinned repository and SHA.")


def request_presigned_url(repository: str, pin: str, token: str) -> str:
    request = Request(
        f"https://api.github.com/repos/{repository}/tarball/{pin}",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "tryjoy-public-ci-dispatcher/1.0",
        },
    )
    try:
        with build_opener(NoRedirect).open(request, timeout=20):
            raise SnapshotError("Snapshot API did not return a redirect.")
    except HTTPError as error:
        if error.code not in (301, 302, 303, 307, 308):
            raise SnapshotError(f"Snapshot API rejected the request (HTTP {error.code}).") from None
        location = error.headers.get("Location", "").strip()
    validate_url(location, repository, pin)
    return location


def gh(*args: str, data: str | None = None) -> str:
    result = subprocess.run(
        ["gh", *args],
        input=data,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if result.returncode != 0:
        lines = [ln.strip() for ln in (result.stderr or "").splitlines() if ln.strip()]
        hint = f": {lines[-1]}" if lines else "."
        raise SnapshotError(f"GitHub CLI operation failed (exit {result.returncode}){hint}")
    return result.stdout


def resolve_read_token() -> str:
    scoped = os.environ.pop("TRYJOY_SNAPSHOT_READ_TOKEN", "").strip()
    if scoped:
        return scoped
    for key in ("DISPATCH_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        token = os.environ.get(key, "").strip()
        if token:
            return token
    token = gh("auth", "token", "--hostname", "github.com").strip()
    if not token:
        raise SnapshotError("GitHub CLI login is required to request snapshots.")
    return token


def resolve_commit_sha(
    repository: str,
    sha: str = "",
    source_dir: Path | None = None,
    ref: str = "HEAD",
) -> str:
    if sha:
        return validate_sha(sha)
    if source_dir is not None:
        resolved_dir = source_dir.resolve()
        result = subprocess.run(
            ["git", "-C", str(resolved_dir), "rev-parse", ref],
            env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            raise SnapshotError("Unable to resolve commit SHA from local source directory.")
        return validate_sha(result.stdout.strip().lower())
    resolved = gh("api", f"repos/{repository}/commits/{ref}", "--jq", ".sha").strip().lower()
    return validate_sha(resolved)


def set_secret(name: str, value: str, secret_env: str = "") -> None:
    cmd = ["secret", "set", name, "--repo", CI_REPO]
    if secret_env:
        if not ENV_NAME_PATTERN.fullmatch(secret_env):
            raise SnapshotError("Environment name is invalid.")
        cmd.extend(["--env", secret_env])
    gh(*cmd, data=value)


def dispatch(
    target: str,
    profile: str = "",
    activity: str = "all",
    sha: str = "",
    source_dir: Path | None = None,
    ref: str = "HEAD",
    secret_prefix: str | None = None,
    secret_env: str = "",
    dry_run: bool = False,
) -> None:
    if target not in TARGETS:
        raise SnapshotError("Unsupported target repository.")
    spec = TARGETS[target]
    selected_profile = profile or str(spec["default_profile"])
    if selected_profile not in spec["profiles"]:
        allowed = ", ".join(spec["profiles"])
        raise SnapshotError(f"Unsupported profile for {target} (expected one of: {allowed}).")

    effective_prefix = (
        str(spec["prefix"]) if secret_prefix is None else validate_secret_prefix(secret_prefix)
    )
    repository = str(spec["repository"])
    workflow = str(spec["workflow"])
    pin = resolve_commit_sha(repository=repository, sha=sha, source_dir=source_dir, ref=ref)

    sha_secret = f"{effective_prefix}{SHA_SUFFIX}"
    url_secret = f"{effective_prefix}{URL_SUFFIX}"

    run_args = [
        "workflow",
        "run",
        workflow,
        "--repo",
        CI_REPO,
        "--ref",
        "main",
        "-f",
        f"profile={selected_profile}",
    ]
    if target == "activity-landing-pages":
        validated_activity = validate_activity_name(activity)
        run_args.extend(["-f", f"activity={validated_activity}"])

    if dry_run:
        summary = {
            "dry_run": True,
            "ci_repo": CI_REPO,
            "target": target,
            "workflow": workflow,
            "profile": selected_profile,
            "pinned_sha": pin,
            "ephemeral_secrets": [sha_secret, url_secret],
            "secret_scope": f"environment:{secret_env}" if secret_env else "repository",
            "dispatch_args": run_args,
        }
        print(json.dumps(summary, indent=2))
        return

    token = resolve_read_token()
    presigned_url = request_presigned_url(repository, pin, token)
    del token

    set_secret(sha_secret, pin, secret_env=secret_env)
    set_secret(url_secret, presigned_url, secret_env=secret_env)
    gh(*run_args)
    print(
        f"Issued 5-minute temporary snapshot for {target} and dispatched {workflow} "
        f"(profile={selected_profile}) on {CI_REPO}@main."
    )


def extract(
    target: str,
    dest: Path,
    secret_prefix: str | None = None,
) -> None:
    if target not in TARGETS:
        raise SnapshotError("Unsupported target repository.")
    spec = TARGETS[target]
    effective_prefix = (
        str(spec["prefix"]) if secret_prefix is None else validate_secret_prefix(secret_prefix)
    )
    repository = str(spec["repository"])

    pin = validate_sha(os.environ.pop(f"{effective_prefix}{SHA_SUFFIX}", "").strip().lower())
    url = os.environ.pop(f"{effective_prefix}{URL_SUFFIX}", "").strip()
    validate_url(url, repository, pin)

    names = repository.replace("/", "-").lower()
    root_pattern = re.compile(rf"{re.escape(names)}-([a-f0-9]{{7,40}})")
    dest.mkdir(parents=True, exist_ok=False)

    with tempfile.TemporaryFile() as archive:
        with build_opener(NoRedirect).open(url, timeout=90) as response:
            if response.status != 200:
                raise SnapshotError("Source snapshot did not return HTTP 200.")
            shutil.copyfileobj(response, archive)
        archive.seek(0)
        with tarfile.open(fileobj=archive, mode="r:gz") as tar:
            members = tar.getmembers()
            if not members:
                raise SnapshotError("Source snapshot archive is empty.")
            root = PurePosixPath(members[0].name).parts[0]
            match = root_pattern.fullmatch(root.lower())
            if not match or not pin.startswith(match.group(1)):
                raise SnapshotError("Source snapshot root does not match the pinned commit.")
            for member in members:
                path = PurePosixPath(member.name)
                if not path.parts or path.parts[0] != root or ".." in path.parts:
                    raise SnapshotError("Source snapshot contains an invalid entry path.")
                if member.islnk():
                    raise SnapshotError("Source snapshot contains an unsupported hard link.")
                if len(path.parts) == 1:
                    if not member.isdir():
                        raise SnapshotError("Source snapshot root is not a directory.")
                    continue
                rel_parts = path.parts[1:]
                if rel_parts[0] == ".git":
                    continue
                member.name = str(PurePosixPath(*rel_parts))
                tar.extract(member, dest, filter="data")

    shutil.rmtree(dest / ".git", ignore_errors=True)
    git_marker = dest / ".git"
    if git_marker.exists() or git_marker.is_symlink():
        git_marker.unlink()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Dispatch or extract 5-minute pre-signed source snapshots for tryjoy-public-ci."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    dispatcher = commands.add_parser("dispatch", help="Issue 5-minute snapshot URL and run workflow")
    dispatcher.add_argument("--target", required=True, choices=sorted(TARGETS))
    dispatcher.add_argument(
        "--profile",
        default="",
        help="Verification profile (activity-landing-pages: all|validate-skins|quick|format|test|build; admin: lint|typecheck|full)",
    )
    dispatcher.add_argument(
        "--activity",
        default="all",
        help="Activity name or 'all' when --target=activity-landing-pages",
    )
    dispatcher.add_argument("--sha", default="", help="40-character commit SHA to verify")
    dispatcher.add_argument("--source-dir", type=Path, default=None, help="Local source checkout")
    dispatcher.add_argument("--ref", default="HEAD", help="Git ref to resolve when --sha is omitted")
    dispatcher.add_argument("--secret-prefix", default=None, help="Override ephemeral secret prefix")
    dispatcher.add_argument("--secret-env", default="", help="Optional GitHub Environment scope")
    dispatcher.add_argument("--dry-run", action="store_true")

    extraction = commands.add_parser("extract", help="Validate and extract snapshot inside CI")
    extraction.add_argument("--target", required=True, choices=sorted(TARGETS))
    extraction.add_argument("--secret-prefix", default=None)
    extraction.add_argument("dest", type=Path)
    return parser


def main(argv: list[str] | None = None) -> None:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0].startswith("-") and raw_argv[0] not in ("-h", "--help"):
        raw_argv = ["dispatch", *raw_argv]
    parser = build_parser()
    args = parser.parse_args(raw_argv)
    try:
        if args.command == "dispatch":
            dispatch(
                target=args.target,
                profile=args.profile,
                activity=args.activity,
                sha=args.sha,
                source_dir=args.source_dir,
                ref=args.ref,
                secret_prefix=args.secret_prefix,
                secret_env=args.secret_env,
                dry_run=args.dry_run,
            )
        else:
            extract(
                target=args.target,
                dest=args.dest,
                secret_prefix=args.secret_prefix,
            )
    except HTTPError as error:
        parser.exit(1, f"Source snapshot request failed (HTTP {error.code}).\n")
    except SnapshotError as error:
        parser.exit(1, f"{error}\n")
    except ValueError:
        parser.exit(1, "Source snapshot input is invalid.\n")
    except (OSError, URLError, tarfile.TarError):
        parser.exit(1, "Source snapshot could not be downloaded, written, or extracted.\n")


if __name__ == "__main__":
    main()
