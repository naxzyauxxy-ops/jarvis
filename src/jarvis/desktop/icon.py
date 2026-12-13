"""Arc-reactor icon drawn at runtime (no binary assets needed for the tray)."""

from __future__ import annotations


def reactor_image(size: int = 64, state: str = "normal"):
    from PIL import Image, ImageDraw, ImageFilter

    colors = {"normal": (0, 240, 255), "alert": (255, 59, 59), "paused": (255, 176, 0)}
    c = colors.get(state, colors["normal"])
    s = size * 4
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    m = s // 16
    d.ellipse([m, m, s - m, s - m], outline=c + (255,), width=s // 14)
    r2 = s // 4
    d.ellipse([r2, r2, s - r2, s - r2], outline=c + (200,), width=s // 22)
    for i in range(10):
        import math

        a = i * math.pi / 5
        cx, cy = s / 2, s / 2
        x1, y1 = cx + math.cos(a) * s * 0.28, cy + math.sin(a) * s * 0.28
        x2, y2 = cx + math.cos(a) * s * 0.40, cy + math.sin(a) * s * 0.40
        d.line([x1, y1, x2, y2], fill=c + (220,), width=s // 28)
    core = s * 3 // 8
    d.ellipse([core, core, s - core, s - core], fill=(220, 255, 255, 255))
    glow = img.filter(ImageFilter.GaussianBlur(s // 30))
    img = Image.alpha_composite(glow, img)
    return img.resize((size, size), Image.LANCZOS)
