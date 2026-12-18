"""CLI test for scripts/captcha_montage.py using a synthetic tile board."""
import json
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "captcha_montage.py"


def _board(path):
    im = Image.new("RGB", (600, 400), (236, 236, 236))
    d = ImageDraw.Draw(im)
    colors = [(200, 40, 40), (40, 120, 200), (40, 160, 80), (210, 160, 30),
              (150, 60, 180), (220, 110, 40), (60, 60, 70)]
    boxes = [(30, 30, 90, 80), (180, 30, 240, 80), (330, 30, 390, 80),
             (480, 30, 540, 80), (100, 200, 160, 250), (280, 200, 340, 250),
             (450, 200, 510, 250)]
    for color, box in zip(colors, boxes):
        d.rectangle(box, fill=color)
    im.save(path)


def _run(*args):
    proc = subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr[-400:]
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    return proc.stdout, payload


def test_auto_mode_finds_all_tiles_with_css_centers(tmp_path):
    img = tmp_path / "board.png"
    out = tmp_path / "montage.png"
    _board(img)
    stdout, data = _run("--image", str(img), "--out", str(out), "--css-w", "1200", "--css-h", "800", "--cell", "100")
    assert stdout.startswith("MONTAGE ")
    assert data["mode"] == "auto" and data["count"] == 7 and out.is_file()
    # Row-major ordering: first tile is the top-left block; centers scale 2x to CSS px.
    first = data["tiles"][0]
    assert abs(first["css_cx"] - 120) <= 6 and abs(first["css_cy"] - 110) <= 6
    assert all(0 <= t["css_cx"] <= 1200 and 0 <= t["css_cy"] <= 800 for t in data["tiles"])


def test_grid_mode_splits_region_deterministically(tmp_path):
    img = tmp_path / "board.png"
    out = tmp_path / "grid.png"
    _board(img)
    _, data = _run("--image", str(img), "--out", str(out), "--grid", "2x2",
                   "--css-w", "600", "--css-h", "400", "--cell", "80")
    assert data["count"] == 4 and [t["index"] for t in data["tiles"]] == [1, 2, 3, 4]
    assert data["tiles"][0]["css_cx"] == 150.0 and data["tiles"][0]["css_cy"] == 100.0
    assert data["tiles"][3]["css_cx"] == 450.0 and data["tiles"][3]["css_cy"] == 300.0
