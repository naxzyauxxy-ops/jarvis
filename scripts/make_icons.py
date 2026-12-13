"""Generate the app icons (PWA PNGs + Windows .ico) from the procedural arc-reactor drawing."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from PIL import Image  # noqa: E402

from jarvis.desktop.icon import reactor_image  # noqa: E402


def on_bg(size: int, pad: float) -> Image.Image:
    bg = Image.new("RGBA", (size, size), (2, 6, 12, 255))
    inner = int(size * (1 - 2 * pad))
    img = reactor_image(inner)
    bg.alpha_composite(img, ((size - inner) // 2, (size - inner) // 2))
    return bg


def main() -> None:
    icons = ROOT / "src" / "jarvis" / "web" / "icons"
    icons.mkdir(parents=True, exist_ok=True)
    on_bg(192, 0.06).save(icons / "icon-192.png")
    on_bg(512, 0.06).save(icons / "icon-512.png")
    on_bg(512, 0.18).save(icons / "icon-maskable.png")  # safe zone for maskable icons
    assets = ROOT / "assets"
    assets.mkdir(exist_ok=True)
    big = reactor_image(256)
    big.save(assets / "jarvis.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    print("icons written")


if __name__ == "__main__":
    main()
