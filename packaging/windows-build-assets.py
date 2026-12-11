"""Generate release assets from tracked art and installed wheel licenses only."""

import importlib.metadata
import shutil
import sys
from pathlib import Path

from PIL import Image


def main():
    root, output = (Path(value).resolve() for value in sys.argv[1:])
    output.mkdir(parents=True, exist_ok=True)
    with Image.open(root / "assets" / "Kaho.icns") as image:
        image.convert("RGBA").save(
            output / "Kaho.ico", sizes=[(16, 16), (32, 32), (48, 48), (128, 128), (256, 256)]
        )
    notices = output / "THIRD-PARTY-NOTICES"
    notices.mkdir()
    for distribution in importlib.metadata.distributions():
        name = distribution.metadata["Name"]
        distribution_notices = notices / name
        distribution_notices.mkdir()
        metadata = distribution.read_text("METADATA")
        if metadata:
            (distribution_notices / "METADATA.txt").write_text(metadata, encoding="utf-8")
        for item in distribution.files or ():
            if not any(token in item.name.lower() for token in ("license", "copying", "notice")):
                continue
            source = Path(distribution.locate_file(item))
            if not source.is_file():
                continue
            target = notices / name / str(item).replace("../", "").replace("..\\", "")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
    shutil.copyfile(Path(sys.base_prefix) / "LICENSE.txt", notices / "PYTHON-LICENSE.txt")
    for name in ("tcl8.6", "tk8.6"):
        license_file = Path(sys.base_prefix) / "tcl" / name / "license.terms"
        if license_file.is_file():
            shutil.copyfile(license_file, notices / (name + "-license.terms"))


if __name__ == "__main__":
    main()
