"""Run after updating emojis. The main/ Docker build cannot access sibling folders."""
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]


def pack():
    with ZipFile(ROOT / "main" / "card_icons.zip", "w") as archive:
        for folder, size in (("champions", 112), ("ranks", 320)):
            for path in sorted((ROOT / "emojis" / folder).glob("*.png")):
                with Image.open(path) as source:
                    icon = source.convert("RGBA")
                icon = icon.crop(icon.getbbox())
                icon.thumbnail((size, size), Image.Resampling.LANCZOS)
                data = BytesIO()
                icon.save(data, "WEBP", quality=94)
                archive.writestr(path.stem.lower() + ".webp", data.getvalue())


if __name__ == "__main__":
    pack()
