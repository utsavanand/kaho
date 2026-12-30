"""Prepare a Windows-managed install/update package from a verified frozen build."""

import argparse
import hashlib
import json
import re
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

from PIL import Image

FOUNDATION = "http://schemas.microsoft.com/appx/manifest/foundation/windows10"
UAP = "http://schemas.microsoft.com/appx/manifest/uap/windows10"
RESCAP = "http://schemas.microsoft.com/appx/manifest/foundation/windows10/restrictedcapabilities"
ROOT = Path(__file__).resolve().parent.parent


def prepare(source, destination, publisher, identity="Utsavanand.Kaho"):
    if not re.fullmatch(r"[A-Za-z0-9.-]{3,50}", identity) or not publisher.startswith("CN="):
        raise ValueError("Use a stable package identity and the signing certificate's exact publisher subject.")
    metadata = json.loads((source / "BUILD-INFO.json").read_text(encoding="utf-8-sig"))
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)-windows", metadata["version"])
    if not match or any(int(part) > 65535 for part in match.groups()):
        raise ValueError("Invalid Windows package version.")
    version = ".".join((*match.groups(), "0"))
    # The release builder owns the input. Refuse incomplete or modified frozen output.
    listed = set()
    for line in (source / "SHA256SUMS.txt").read_text(encoding="ascii").splitlines():
        digest, name = line.split("  ", 1)
        path = (source / name).resolve()
        if not path.is_relative_to(source.resolve()) or not path.is_file():
            raise ValueError("Invalid release manifest path.")
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError(f"Release file changed: {name}")
        listed.add(path)
    actual = {path.resolve() for path in source.rglob("*") if path.is_file()
              and path != source / "SHA256SUMS.txt"}
    if listed != actual or (source / "Kaho.exe").resolve() not in listed:
        raise ValueError("Incomplete release manifest.")
    shutil.copytree(source, destination)
    assets = destination / "Assets"
    assets.mkdir()
    with Image.open(ROOT / "assets" / "Kaho.icns") as image:
        for size in (44, 50, 150):
            image.convert("RGBA").resize((size, size)).save(assets / f"Logo{size}.png")
    for prefix, namespace in (("", FOUNDATION), ("uap", UAP), ("rescap", RESCAP)):
        ET.register_namespace(prefix, namespace)
    package = ET.Element(f"{{{FOUNDATION}}}Package", IgnorableNamespaces="uap rescap")
    def child(parent, name, text=None, **attributes):
        element = ET.SubElement(parent, f"{{{FOUNDATION}}}{name}", attributes)
        element.text = text
        return element
    child(package, "Identity", Name=identity, Publisher=publisher, Version=version, ProcessorArchitecture="x64")
    properties = child(package, "Properties")
    child(properties, "DisplayName", "Kaho")
    child(properties, "PublisherDisplayName", "Kaho")
    child(properties, "Description", "Local-first voice dictation and spoken edits")
    child(properties, "Logo", "Assets\\Logo50.png")
    resources = child(package, "Resources")
    child(resources, "Resource", Language="en-US")
    dependencies = child(package, "Dependencies")
    child(dependencies, "TargetDeviceFamily", Name="Windows.Desktop", MinVersion="10.0.19041.0",
          MaxVersionTested="10.0.26100.0")
    applications = child(package, "Applications")
    application = child(applications, "Application", Id="Kaho", Executable="Kaho.exe",
                        EntryPoint="Windows.FullTrustApplication")
    ET.SubElement(application, f"{{{UAP}}}VisualElements", {
        "DisplayName": "Kaho", "Description": "Voice dictation and spoken edits",
        "Square150x150Logo": "Assets\\Logo150.png", "Square44x44Logo": "Assets\\Logo44.png",
        "BackgroundColor": "transparent",
    })
    capabilities = child(package, "Capabilities")
    ET.SubElement(capabilities, f"{{{RESCAP}}}Capability", Name="runFullTrust")
    ET.ElementTree(package).write(destination / "AppxManifest.xml", encoding="utf-8", xml_declaration=True)
    return {"version": version, "label": f"Kaho-{'.'.join(match.groups())}-windows-x64"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--publisher", required=True)
    parser.add_argument("--identity", default="Utsavanand.Kaho")
    args = parser.parse_args()
    print(json.dumps(prepare(args.source, args.destination, args.publisher, args.identity)))


if __name__ == "__main__":
    main()
