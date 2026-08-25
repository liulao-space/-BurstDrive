import shutil
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parent.parent
SIZE = 1024
GREEN = (50, 255, 142)
BLUE = (64, 230, 255)


def rounded_gradient() -> Image.Image:
    img = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    mask = Image.new("L", (SIZE, SIZE), 0)
    ImageDraw.Draw(mask).rounded_rectangle([16, 16, SIZE - 16, SIZE - 16], radius=200, fill=255)
    grad = Image.new("RGBA", (SIZE, SIZE))
    top = (7, 18, 11)
    bottom = (1, 3, 2)
    gd = ImageDraw.Draw(grad)
    for y in range(SIZE):
        t = y / SIZE
        gd.line([(0, y), (SIZE, y)], fill=tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3)) + (255,))
    glow = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse([120, -260, 900, 420], fill=GREEN + (52,))
    glow = glow.filter(ImageFilter.GaussianBlur(90))
    img = Image.composite(Image.alpha_composite(grad, glow), img, mask)
    return img


def bolt(img: Image.Image) -> None:
    d = ImageDraw.Draw(img)
    pts = [(492, 128), (836, 470), (604, 470), (712, 896), (300, 508), (532, 508)]
    halo = Image.new("RGBA", img.size, (0, 0, 0, 0))
    ImageDraw.Draw(halo).polygon(pts, fill=GREEN + (110,))
    halo = halo.filter(ImageFilter.GaussianBlur(46))
    img.alpha_composite(halo)
    d.polygon(pts, fill=GREEN + (255,))
    d.rounded_rectangle([806, 500, 900, 520], radius=10, fill=BLUE + (230,))
    d.rounded_rectangle([752, 548, 900, 566], radius=9, fill=(64, 230, 255, 130))


def write_icns(here: Path, icon: Image.Image) -> None:
    setdir = here / "icon.iconset"
    setdir.mkdir(exist_ok=True)
    for res in ("16x16", "32x32", "128x128", "256x256", "512x512"):
        n = int(res.split("x")[0])
        icon.resize((n, n), Image.LANCZOS).save(setdir / f"icon_{res}.png")
        icon.resize((n * 2, n * 2), Image.LANCZOS).save(setdir / f"icon_{res}@2x.png")
    subprocess.run(
        ["iconutil", "-c", "icns", str(setdir), "-o", str(here / "icon.icns")],
        check=True,
    )
    shutil.rmtree(setdir)


def main() -> None:
    here = ROOT / "resources"
    (here / "bin").mkdir(parents=True, exist_ok=True)
    icon = rounded_gradient()
    bolt(icon)
    icon.save(here / "icon.png")
    icon.resize((256, 256), Image.LANCZOS).save(
        here / "icon.ico",
        sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)],
    )
    if sys.platform == "darwin":
        try:
            write_icns(here, icon)
        except Exception as exc:
            print("icns skipped:", exc)
    names = [n for n in ("icon.png", "icon.icns", "icon.ico") if (here / n).exists()]
    print("icons written:", ", ".join(names))


if __name__ == "__main__":
    main()
