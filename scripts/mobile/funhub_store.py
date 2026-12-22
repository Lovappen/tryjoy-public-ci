"""App Store profile and upload metadata only. No signing key or IPA here."""
import base64
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from funhub_profiles import API, PINS, NoRedirect, check, digest, reference, request, rows, seal, token

VERSION = "1.1.0"
BUILD = "2116"


def profile(auth, profiles, bundle, cert):
    kind = "IOS_APP_STORE"
    expected = [reference(cert)]
    for item in profiles:
        info = item["attributes"]
        if info["profileType"] != kind or info["profileState"] != "ACTIVE":
            continue
        path = "profiles/" + item["id"]
        if reference(request(API + path + "/bundleId", auth)["data"]) != reference(bundle):
            continue
        if [reference(x) for x in rows(auth, path + "/certificates")] == expected:
            return request(API + path, auth)["data"]["attributes"]["profileContent"]

    name = "Store " + digest(bundle["id"])[:16] + "-" + PINS["certificate"][:8] + "-" + BUILD
    data = dict(type="profiles", attributes=dict(name=name, profileType=kind),
                relationships=dict(bundleId=dict(data=reference(bundle)), certificates=dict(data=expected)))
    info = request(API + "profiles", auth, {"data": data})["data"]["attributes"]
    check(info["profileType"] == kind and info["profileState"] == "ACTIVE")
    return info["profileContent"]


def saved(value):
    Path(os.environ["RUNNER_TEMP"], "response.enc").write_bytes(seal(value))


def run():
    action = os.environ["OPERATION"]
    check(action in ("profiles", "reserve", "commit", "status"))
    auth = token()
    print("Checking pinned bundle and App Store access", flush=True)
    bundles = list(rows(auth, "bundleIds"))
    targets = []
    for pin in PINS["sources"]:
        match, = [b for b in bundles if digest(b["attributes"]["identifier"]) == pin["bundle"]]
        targets.append(match)
    check(len(targets) == 2)
    app_id = min((x["attributes"]["identifier"] for x in targets), key=len)
    apps = list(rows(auth, "apps", **{"filter[bundleId]": app_id}))
    if len(apps) != 1:
        raise SystemExit("No unique App Store Connect app for pinned bundle")
    app = apps[0]
    builds = dict(**{"filter[app]": app["id"], "filter[version]": BUILD,
                     "filter[preReleaseVersion.version]": VERSION, "filter[preReleaseVersion.platform]": "IOS"})
    existing = list(rows(auth, "builds", **builds))
    if existing:
        print("Build state:", existing[0]["attributes"]["processingState"], flush=True)
        if action != "status":
            raise SystemExit("Build already present")
        return saved({"processing": existing[0]["attributes"]["processingState"]})
    if action == "profiles":
        print("Checking distribution certificate and App Store profiles", flush=True)
        cert, = [x for x in rows(auth, "certificates") if x["attributes"].get("certificateContent") and
                 hashlib.sha256(base64.b64decode(x["attributes"]["certificateContent"])).hexdigest() == PINS["certificate"]]
        profiles = list(rows(auth, "profiles"))
        return saved([profile(auth, profiles, b, cert) for b in targets])

    attrs = dict(cfBundleVersion=BUILD, cfBundleShortVersionString=VERSION, platform="IOS")
    uploads = list(rows(auth, "apps/" + app["id"] + "/buildUploads",
                        **{"filter[" + k + "]": v for k, v in attrs.items()}))
    if action == "status":
        states = [x["attributes"]["state"] for x in uploads]
        print("Upload states:", [x["state"] for x in states], flush=True)
        return saved(states)
    size = int(os.environ["FILE_SIZE"])
    checksum = os.environ["SHA256"]
    check(1000000 < size < 200000000 and re.fullmatch("[0-9a-f]{64}", checksum))
    name = "App-" + checksum + ".ipa"
    if not uploads and action == "reserve":
        data = dict(type="buildUploads", attributes=attrs, relationships=dict(app=dict(data=reference(app))))
        uploads = [request(API + "buildUploads", auth, {"data": data})["data"]]
    upload, = uploads
    check(upload["attributes"]["state"]["state"] == "AWAITING_UPLOAD")
    files = list(rows(auth, "buildUploads/" + upload["id"] + "/buildUploadFiles"))
    if not files and action == "reserve":
        data = dict(type="buildUploadFiles", attributes=dict(assetType="ASSET", uti="com.apple.ipa",
                    fileSize=size, fileName=name), relationships=dict(buildUpload=dict(data=reference(upload))))
        files = [request(API + "buildUploadFiles", auth, {"data": data})["data"]]
    f, = files
    path = API + "buildUploadFiles/" + f["id"]
    info = request(path, auth)["data"]["attributes"]
    check(info["fileSize"] == size and info["fileName"] == name and info["assetType"] == "ASSET")
    if action == "reserve":
        operations = info.get("uploadOperations") or f["attributes"].get("uploadOperations")
        check(operations and sum(x["length"] for x in operations) == size)
        return saved(operations)
    checksums = dict(file=dict(hash=checksum, algorithm="SHA_256"))
    data = dict(reference(f), attributes=dict(uploaded=True, sourceFileChecksums=checksums))
    req = urllib.request.Request(path, json.dumps({"data": data}).encode(),
                                {"Authorization": "Bearer " + auth, "Content-Type": "application/json"}, method="PATCH")
    with urllib.request.build_opener(NoRedirect).open(req, timeout=60) as r:
        check(r.status in (200, 204))
    print("File committed", flush=True)
    for _ in range(24):
        state = request(API + "buildUploads/" + upload["id"], auth)["data"]["attributes"]["state"]
        if state["state"] in ("FAILED", "COMPLETE"):
            break
        time.sleep(10)
    print("Upload state:", state["state"], flush=True)
    saved([state])


if __name__ == "__main__":
    try:
        run()
    except urllib.error.HTTPError as exc:
        try:
            errors = json.load(exc).get("errors", [])
            print("Apple error codes:", [e.get("code") for e in errors])
            saved({"errors": errors})
        except Exception:
            pass
        raise SystemExit("Apple HTTP " + str(exc.code)) from None
    except Exception as exc:
        raise SystemExit("Stopped at line " + str(__import__("traceback").extract_tb(exc.__traceback__)[-1].lineno)
                         + ": " + type(exc).__name__) from None
