"""Opt-in reporting and verified Windows-only update downloads."""

import hashlib
import json
import platform
import re
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

from windows_features import VERSION, NoRedirect

REPOSITORY = "https://github.com/utsavanand/kaho"
REPORT_URL = "https://kaho.utsava.xyz/api/kaho-report"
REPORT_EMAIL = "getutsava@gmail.com"
MAX_PACKAGE = 2 * 1024**3


def report_payload(settings, description, email="", log=""):
    description = description.strip()
    if not 3 <= len(description) <= 5000 or len(email) > 254:
        raise ValueError("Enter a description of 3-5000 characters and an optional email.")
    # Deliberate whitelist: no endpoints, paths, dictionary, credentials or transcripts.
    diagnostics = {
        "platform": "Windows", "windows_version": platform.version(),
        "hotkey": settings.hotkey, "trigger": settings.trigger,
        "speech_engine": settings.speech_engine, "stt_backend": settings.stt_backend,
        "rewrite": settings.rewrite, "rewrite_backend": settings.backend,
    }
    return {"version": VERSION, "description": description, "email": email.strip(),
            "diagnostics": json.dumps(diagnostics), "log": log[-40000:]}


def send_report(payload, offline=False):
    if offline:
        raise ValueError("Reporting is disabled in offline mode.")
    request = urllib.request.Request(REPORT_URL, json.dumps(payload).encode("utf-8"),
                                     {"Content-Type": "application/json", "User-Agent": f"Kaho/{VERSION}"})
    # No retry after an ambiguous POST: it could create a duplicate report.
    with urllib.request.build_opener(NoRedirect).open(request, timeout=15) as response:
        result = json.loads(response.read(100_000))
    if result.get("ok") is not True:
        raise RuntimeError("The report service did not confirm submission.")
    return result.get("id")


def version_tuple(value):
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)(?:\.(\d+))?(?:-windows)?", value)
    return tuple(int(part or 0) for part in match.groups()) if match else None


def choose_update(releases, current=VERSION):
    candidates = []
    for release in releases:
        version = version_tuple(release.get("tag_name", ""))
        if release.get("draft") or release.get("prerelease") or not version or version <= version_tuple(current):
            continue
        name = f"Kaho-{'.'.join(str(part) for part in version[:3])}-windows-x64.msix"
        for asset in release.get("assets", []):
            url, digest = asset.get("browser_download_url", ""), asset.get("digest", "")
            if (asset.get("name") == name and url ==
                    f"{REPOSITORY}/releases/download/{release['tag_name']}/{name}"
                    and re.fullmatch(r"sha256:[a-fA-F0-9]{64}", digest or "")
                    and type(asset.get("size")) is int and 0 < asset["size"] <= MAX_PACKAGE):
                candidates.append((version, {"version": release["tag_name"], "url": url,
                                             "sha256": digest[7:].lower(), "size": asset["size"], "name": name}))
    return max(candidates, key=lambda row: row[0])[1] if candidates else None


def check_update():
    request = urllib.request.Request("https://api.github.com/repos/utsavanand/kaho/releases?per_page=30",
                                     headers={"User-Agent": f"Kaho/{VERSION}"})
    with urllib.request.build_opener(NoRedirect).open(request, timeout=10) as response:
        raw = response.read(2_000_001)
    if len(raw) > 2_000_000:
        raise ValueError("Release metadata exceeds the limit.")
    releases = json.loads(raw)
    if not isinstance(releases, list):
        raise TypeError("Invalid release metadata.")
    return choose_update(releases)


class ReleaseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urlsplit(newurl)
        if (target.scheme != "https" or target.username or target.password or target.port not in (None, 443)
                or target.hostname not in ("github.com", "release-assets.githubusercontent.com",
                                           "objects.githubusercontent.com")):
            raise ValueError("Untrusted release redirect.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download_update(update, directory, progress=lambda _done, _total: None, cancelled=lambda: False):
    if cancelled():
        raise RuntimeError("Update cancelled.")
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    # Unique file; never replace a running installation or extract an untrusted archive.
    path = None
    try:
        digest, received = hashlib.sha256(), 0
        with tempfile.NamedTemporaryFile(prefix="Kaho-update-", suffix=".partial", dir=directory,
                                          delete=False) as temporary:
            path = Path(temporary.name)
            with urllib.request.build_opener(ReleaseRedirect).open(update["url"], timeout=30) as response:
                while chunk := response.read(1024 * 1024):
                    if cancelled():
                        raise RuntimeError("Update cancelled.")
                    received += len(chunk)
                    if received > update["size"] or received > MAX_PACKAGE:
                        raise ValueError("Unexpected package size.")
                    temporary.write(chunk)
                    digest.update(chunk)
                    progress(received, update["size"])
        if cancelled():
            raise RuntimeError("Update cancelled.")
        if received != update["size"] or digest.hexdigest() != update["sha256"]:
            raise ValueError("Package integrity verification failed.")
        verified = path.with_suffix(".msix")
        path.rename(verified)
        return verified
    finally:
        if path:
            path.unlink(missing_ok=True)
