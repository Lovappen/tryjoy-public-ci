"""Verify a Pocket release workflow artifact and stage its single Linux host."""
import hashlib
import io
import json
import os
import re
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

LIMIT = 32 * 1024 * 1024
NAME = "libpocket_flutter.so"
API = "https://api.github.com/repos/PocketFlutter/pocket-releases"


class Direct(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request(url, limit, token=None):
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "pocket-runtime-verifier"}
    if token:
        headers["Authorization"] = "Bearer " + token
    opener = urllib.request.build_opener(Direct())
    with opener.open(urllib.request.Request(url, headers=headers), timeout=25) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError()
    return data


def main():
    phase = 71
    try:
        spec = os.environ["LINUX_RUNTIME"]
        token = os.environ["GH_TOKEN"]
        match = re.fullmatch(r"([1-9][0-9]{0,18}):([1-9][0-9]{0,18}):([a-f0-9]{64})", spec)
        if not match or not token:
            return phase
        run, artifact, digest = match.groups()
        phase = 72
        run_info = json.loads(request(f"{API}/actions/runs/{run}", 1024 * 1024, token))
        if (str(run_info.get("id")), run_info.get("path"), run_info.get("head_branch"),
                run_info.get("event")) != (run, ".github/workflows/flutter-open-sdk-release.yml", "main", "workflow_dispatch"):
            return phase
        if run_info.get("head_repository", {}).get("full_name", "").lower() != "pocketflutter/pocket-releases":
            return phase
        attempt = run_info.get("run_attempt")
        if type(attempt) is not int or attempt < 1:
            return phase
        jobs = json.loads(request(f"{API}/actions/runs/{run}/attempts/{attempt}/jobs?per_page=100", 4 * 1024 * 1024, token))
        linux = [job for job in jobs["jobs"] if job.get("name") == "build-linux-x64"]
        if jobs.get("total_count") != len(jobs["jobs"]) or len(linux) != 1 or linux[0].get("conclusion") != "success":
            return phase
        phase = 73
        item = json.loads(request(f"{API}/actions/artifacts/{artifact}", 1024 * 1024, token))
        if (str(item.get("id")), str(item.get("workflow_run", {}).get("id")), item.get("name"),
                item.get("expired"), item.get("digest")) != (artifact, run, "pocket-flutter-linux-x64", False, "sha256:" + digest):
            return phase
        advertised = item.get("size_in_bytes")
        if type(advertised) is not int or not 0 < advertised <= LIMIT:
            return phase
        phase = 74
        try:
            archive = request(f"{API}/actions/artifacts/{artifact}/zip", LIMIT, token)
        except urllib.error.HTTPError as redirect:
            if redirect.code != 302:
                return phase
            url = redirect.headers.get("Location", "")
            target = urllib.parse.urlsplit(url)
            host = target.hostname or ""
            if (target.scheme != "https" or target.username or target.password or
                    target.port not in (None, 443) or not host.endswith((".blob.core.windows.net", ".actions.githubusercontent.com"))):
                return phase
            archive = request(url, LIMIT)
        if len(archive) != advertised or hashlib.sha256(archive).hexdigest() != digest:
            return phase
        phase = 75
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            entries = bundle.infolist()
            if len(entries) != 1:
                return phase
            entry = entries[0]
            mode = stat.S_IFMT(entry.external_attr >> 16)
            if entry.filename != NAME or mode not in (0, stat.S_IFREG) or entry.is_dir() or not 64 <= entry.file_size <= LIMIT:
                return phase
            with bundle.open(entry) as source:
                library = source.read(LIMIT + 1)
        if (len(library) != entry.file_size or library[:7] != b"\x7fELF\x02\x01\x01"
                or library[16:20] != b"\x03\x00\x3e\x00"):
            return phase
        phase = 76
        target_dir = Path(os.environ["RUNNER_TEMP"]) / "arena-host"
        target_dir.mkdir(mode=0o700)
        with (target_dir / NAME).open("xb") as output:
            output.write(library)
    except Exception:
        return phase
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
