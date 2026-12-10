"""Crop the portal screenshots in Media/ for the submission document and cover personal details (the account
holder's name in "Created by", the browser's address bar). Writes docs/submission/figures/screens/."""
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "Media"
OUT = Path(__file__).parent / "figures" / "screens"
OUT.mkdir(parents=True, exist_ok=True)
COVER = (32, 32, 32)  # the portal's dark background, so the cover reads as blank space


def prepare(source: str, target: str, crop: tuple[int, int, int, int] | None = None, covers: list[tuple[int, int, int, int]] = ()):
    image = Image.open(SRC / source).convert("RGB")
    draw = ImageDraw.Draw(image)
    for box in covers:
        draw.rectangle(box, fill=COVER)
    if crop:
        image = image.crop(crop)
    image.save(OUT / target, optimize=True)
    print(target, image.size)


# Agents list: no personal details.
prepare("Screenshot 2026-12-10 082343.png", "agents.png")
# Evaluations list: cover the account holder's name under Created by.
prepare("Screenshot 2026-12-10 082619.png", "evaluations.png", covers=[(1470, 585, 1675, 628)])
# red_flags run: drop the browser bar (address, account prompts) and cover the name under Created by.
prepare("Screenshot 2026-12-09 231649.png", "eval-red-flags.png", crop=(0, 132, 1915, 790), covers=[(370, 495, 580, 532)])
# red_flags per-case results: no personal details.
prepare("Screenshot 2026-12-09 232452.png", "eval-red-flags-cases.png")
# Foundry Traces page for the run on 10 Dec 2026: no personal details.
prepare("Screenshot 2026-12-10 085433.png", "traces.png")
