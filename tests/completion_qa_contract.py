"""Contract tests for H3TierExport `completion-qa` standards library and CLI entrypoint."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

PRODUCT = Path(__file__).resolve().parents[1]
EXE = Path(os.environ.get("H3TIEREXPORT_EXE", PRODUCT / "build" / "candidate" / "H3TierExport.exe"))
SCRIPTS_DIR = PRODUCT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from completion_qa_audit import run_audit  # noqa: E402


def _draw_lizard(
    w: int = 180,
    h: int = 150,
    scale: float = 1.0,
    dy: int = 0,
    leg_dx: int = 0,
    body_rgb: tuple[int, int, int] = (72, 108, 66),
    flip_lr: bool = False,
    soft_red_halo: bool = False,
    white_pocket: bool = False,
    detached_chunk: bool = False,
    corner_alpha: int = 0,
) -> Image.Image:
    im = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    cx, cy = w // 2, h // 2 + dy
    rw, rh = int(42 * scale), int(24 * scale)
    # Torso
    d.ellipse([cx - rw, cy - rh, cx + rw, cy + rh], fill=(*body_rgb, 255))
    # Tail pointing left, head pointing right (clear directional asymmetry)
    d.polygon(
        [
            (cx - rw + 6, cy - int(6 * scale)),
            (cx - rw - int(28 * scale), cy + int(10 * scale)),
            (cx - rw + 8, cy + int(10 * scale)),
        ],
        fill=(body_rgb[0] - 8, body_rgb[1] - 10, body_rgb[2], 255),
    )
    d.ellipse(
        [cx + rw - int(10 * scale), cy - int(24 * scale), cx + rw + int(22 * scale), cy - int(2 * scale)],
        fill=(body_rgb[0] + 10, body_rgb[1], body_rgb[2], 255),
    )
    # Two legs shifted smoothly (front leg swings slightly further so centroid strides without symmetry cancellation)
    for idx_leg, base_x in enumerate((-int(16 * scale), int(18 * scale))):
        lx = cx + base_x + (leg_dx if idx_leg == 1 else leg_dx // 2)
        d.rectangle(
            [lx - int(9 * scale), cy + int(12 * scale), lx + int(9 * scale), cy + int(38 * scale)],
            fill=(body_rgb[0] - 5, body_rgb[1] - 5, body_rgb[2], 255),
        )
    if soft_red_halo:
        d.rectangle([cx - 35, cy - rh - 14, cx + 30, cy - rh], fill=(225, 48, 36, 95))
    if white_pocket:
        d.rectangle([cx - 12, cy - 4, cx + 4, cy + 12], fill=(250, 250, 250, 255))
    if detached_chunk:
        d.rectangle([w - 18, 6, w - 4, 22], fill=(72, 108, 66, 255))
    if flip_lr:
        im = im.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
    if corner_alpha > 0:
        arr = np.asarray(im, dtype=np.uint8).copy()
        arr[0, 0, 3] = corner_alpha
        im = Image.fromarray(arr, mode="RGBA")
    return im


def _populate_clean_unit(unit_dir: Path, nat_dir: Path | None = None) -> None:
    unit_dir.mkdir(parents=True, exist_ok=True)
    # Cyclic smooth walk loop: 0..5 with gradual 3px leg stride and steady torso
    offsets = [-4, -1, 2, 4, 2, -1]
    for i, ldx in enumerate(offsets):
        im = _draw_lizard(leg_dx=ldx)
        im.save(unit_dir / f"0_{i}.png")
        if nat_dir is not None:
            nat_dir.mkdir(parents=True, exist_ok=True)
            im.resize((60, 50), Image.Resampling.NEAREST).save(nat_dir / f"0_{i}.png")
    for fname in ("1_0.png", "2_0.png", "4_0.png"):
        im = _draw_lizard(leg_dx=0)
        im.save(unit_dir / fname)
        if nat_dir is not None:
            im.resize((60, 50), Image.Resampling.NEAREST).save(nat_dir / fname)


class CompletionQaContract(unittest.TestCase):
    def invoke(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(EXE), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )

    def test_clean_unit_passes_cli_and_audit(self) -> None:
        res = self.invoke("completion-qa", "catalog")
        self.assertEqual(res.returncode, 0, res.stderr)
        cat = json.loads(res.stdout)
        self.assertEqual(cat["schema"], "h3.tier-export.completion-qa-standards.v1")
        self.assertIn("creature-full-def", cat["profiles"])

        with tempfile.TemporaryDirectory(prefix="cqa-pass-") as tmp:
            root = Path(tmp)
            unit = root / "unit"
            nat = root / "nat"
            rep = root / "report.json"
            sheet = root / "sheet.jpg"
            _populate_clean_unit(unit, nat)
            cli = self.invoke(
                "completion-qa",
                "audit",
                "--unit-dir", str(unit),
                "--native-frames-dir", str(nat),
                "--identity", "TESTUNIT",
                "--report-out", str(rep),
                "--contact-sheet-out", str(sheet),
            )
            self.assertEqual(cli.returncode, 0, cli.stdout + cli.stderr)
            self.assertTrue(rep.is_file())
            self.assertTrue(sheet.is_file())
            payload = json.loads(rep.read_text(encoding="utf-8"))
            self.assertEqual(payload["summary"]["status"], "PASS")
            self.assertEqual(payload["summary"]["error_count"], 0)

    def test_catches_all_eight_defect_classes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cqa-fail-") as tmp:
            root = Path(tmp)
            unit = root / "unit"
            nat = root / "nat"
            _populate_clean_unit(unit, nat)

            # 1. Bloated body + dorsal red spine halo on 4_0
            _draw_lizard(scale=1.35, soft_red_halo=True).save(unit / "4_0.png")
            # 2. Shifted color/luma + white pocket + corner alpha on 2_0
            _draw_lizard(body_rgb=(190, 95, 45), white_pocket=True, corner_alpha=255).save(unit / "2_0.png")
            # 3. Orientation flipped on 4_1 (clean silhouette without detached fragment skewing bbox)
            _draw_lizard(flip_lr=True).save(unit / "4_1.png")
            if (nat / "4_0.png").is_file():
                Image.open(nat / "4_0.png").save(nat / "4_1.png")
            # 4. Detached chunk on 1_0
            _draw_lizard(detached_chunk=True).save(unit / "1_0.png")
            # 5. Walk defects: duplicate stutter (0_1 == 0_0) + vertical bobbing + jerky leg flip + non-3x canvas size on 0_3
            _draw_lizard(leg_dx=-4).save(unit / "0_1.png")
            _draw_lizard(leg_dx=14, dy=-22).save(unit / "0_2.png")
            _draw_lizard(w=179, h=149, leg_dx=-14, dy=20).save(unit / "0_3.png")
            _draw_lizard(leg_dx=14, dy=-18).save(unit / "0_4.png")
            # 5. Stray non-canonical PNG filename
            _draw_lizard().save(unit / "stray_junk.png")

            report, code = run_audit(unit_dir=unit, native_frames_dir=nat, identity="FAILUNIT", tool_root=PRODUCT)
            self.assertEqual(code, 1)
            codes = {f["code"] for f in report["findings"]}
            expected = {
                "NON_CANONICAL_PNG_NAME",
                "CANVAS_NOT_3X_MULTIPLE",
                "NON_TRANSPARENT_CORNER",
                "ENCLOSED_WHITE_POCKET",
                "DORSAL_SPINE_RED_HALO",
                "BODY_SCALE_BLOATED",
                "COLOR_TONE_OR_LUMA_DRIFT",
                "DETACHED_LIMB_OR_FRAGMENT",
                "HORIZONTAL_ORIENTATION_REVERSED_VS_NATIVE",
                "WALK_DUPLICATE_STUTTER_FRAME",
                "WALK_VERTICAL_BOB_JITTER",
            }
            missing = expected - codes
            self.assertFalse(missing, f"Missing expected codes: {missing}; got {sorted(codes)}")


if __name__ == "__main__":
    unittest.main()
