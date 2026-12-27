"""Post-completion Quality Assurance (QA) engine backed by H3TierExport's expandable standards library.

Audits completed asset directories (masters or 3X outputs) against versioned rules in
``scripts/data/completion_qa_standards.json``. Read-only relative to source artwork: writes
only JSON reports and visual contact sheets to explicit output paths or build/experiments.
Never automatically approves art or deploys into game directories.
"""
from __future__ import annotations

from tool_paths import resolve_tool_root

import argparse
from collections import deque
import datetime as dt
import hashlib
import json
import math
import re
import sys
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

from asset_repair import cie_lab

PRODUCT = resolve_tool_root(__file__)
STANDARDS_REL = Path("scripts") / "data" / "completion_qa_standards.json"
REPORT_SCHEMA = "h3.tier-export.completion-qa-report.v1"
CANONICAL_RE = re.compile(r"^(?P<group>\d+)_(?P<frame>\d+)\.png$", re.IGNORECASE)
IGNORED_SUBDIRS = {"待删除", "backup", "backups", "_backup", "raw", "qa_reports"}


class CompletionQAError(ValueError):
    """Raised when CLI inputs or standards configuration fail closed."""


def resolve_standards_path(tool_root: Path | None = None) -> Path:
    """Locate completion_qa_standards.json in frozen runtime or source tree."""
    here = Path(__file__).resolve().parent
    candidates = [
        here / "data" / "completion_qa_standards.json",
        (tool_root or PRODUCT) / STANDARDS_REL,
        PRODUCT / STANDARDS_REL,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise CompletionQAError(f"STANDARDS_LIBRARY_MISSING: {candidates[0]}")


def load_standards(tool_root: Path | None = None) -> tuple[dict[str, Any], Path, str]:
    """Load and validate the completion QA standards library JSON and its SHA-256."""
    path = resolve_standards_path(tool_root)
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    data = json.loads(raw.decode("utf-8-sig"))
    if data.get("schema") != "h3.tier-export.completion-qa-standards.v1":
        raise CompletionQAError(f"INVALID_STANDARDS_SCHEMA: {data.get('schema')}")
    if not isinstance(data.get("profiles"), dict) or not data["profiles"]:
        raise CompletionQAError("STANDARDS_PROFILES_EMPTY")
    return data, path, digest


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def parse_def_slots(def_path: Path) -> tuple[set[tuple[int, int]], dict[tuple[int, int], tuple[int, int]], dict[tuple[int, int], dict[str, Any]]]:
    """Parse canonical slots, physical owner aliases, and crop/canvas geometry from checkpoint or VCMI DEF JSON."""
    raw = json.loads(def_path.read_text(encoding="utf-8-sig"))
    slots: set[tuple[int, int]] = set()
    owner_map: dict[tuple[int, int], tuple[int, int]] = {}
    geom_map: dict[tuple[int, int], dict[str, Any]] = {}

    if raw.get("schema") == "h3.reference-library.identity-checkpoint.v1" and isinstance(raw.get("images"), dict):
        for _key, entry in raw["images"].items():
            if not isinstance(entry, dict):
                continue
            parts = str(_key).split(":")
            if len(parts) >= 4 and parts[-2].isdigit() and parts[-1].isdigit():
                gk = (int(parts[-2]), int(parts[-1]))
                slots.add(gk)
                prov = entry.get("provenance") or {}
                owner = prov.get("physical_owner_slot")
                if isinstance(owner, list) and len(owner) == 2:
                    owner_map[gk] = (int(owner[0]), int(owner[1]))
                else:
                    owner_map[gk] = gk
                if isinstance(prov.get("crop"), list) and len(prov["crop"]) == 2:
                    geom_map[gk] = {
                        "canvas": prov.get("canvas"),
                        "crop": prov.get("crop"),
                        "origin": prov.get("origin"),
                    }
        return slots, owner_map, geom_map

    seqs = raw.get("sequences") or raw.get("groups") or []
    for entry in seqs:
        if not isinstance(entry, dict):
            continue
        grp = entry.get("group")
        if not isinstance(grp, int):
            continue
        for idx, frame_item in enumerate(entry.get("frames") or []):
            if isinstance(frame_item, str):
                stem = Path(frame_item).stem
                m = CANONICAL_RE.match(stem + ".png")
                gk = (grp, idx)
                slots.add(gk)
                owner_map[gk] = (int(m.group("group")), int(m.group("frame"))) if m else gk
            else:
                gk = (grp, idx)
                slots.add(gk)
                owner_map[gk] = gk
    return slots, owner_map, geom_map


def _connected_components_8(mask: np.ndarray) -> list[dict[str, Any]]:
    """Fast 8-connected component extractor returning area and bbox for boolean masks."""
    h, w = mask.shape
    ys, xs = np.nonzero(mask)
    if len(ys) == 0:
        return []
    visited = np.zeros_like(mask, dtype=bool)
    comps: list[dict[str, Any]] = []
    neighbors = ((-1, -1), (-1, 0), (-1, 1), (0, -1), (0, 1), (1, -1), (1, 0), (1, 1))
    for sy, sx in zip(ys.tolist(), xs.tolist()):
        if visited[sy, sx]:
            continue
        q = deque([(sy, sx)])
        visited[sy, sx] = True
        area = 0
        min_x = max_x = sx
        min_y = max_y = sy
        while q:
            cy, cx = q.popleft()
            area += 1
            if cx < min_x:
                min_x = cx
            if cx > max_x:
                max_x = cx
            if cy < min_y:
                min_y = cy
            if cy > max_y:
                max_y = cy
            for dy, dx in neighbors:
                ny, nx = cy + dy, cx + dx
                if 0 <= ny < h and 0 <= nx < w and mask[ny, nx] and not visited[ny, nx]:
                    visited[ny, nx] = True
                    q.append((ny, nx))
        comps.append({"area": area, "bbox": [min_x, min_y, max_x + 1, max_y + 1]})
    comps.sort(key=lambda c: c["area"], reverse=True)
    return comps


def _border_flood_bg(alpha_low_mask: np.ndarray) -> np.ndarray:
    """Return boolean mask of transparent/background pixels reachable from canvas edges."""
    h, w = alpha_low_mask.shape
    outside = np.zeros((h, w), dtype=bool)
    q: deque[tuple[int, int]] = deque()
    for x in range(w):
        if alpha_low_mask[0, x] and not outside[0, x]:
            outside[0, x] = True
            q.append((0, x))
        if h > 1 and alpha_low_mask[h - 1, x] and not outside[h - 1, x]:
            outside[h - 1, x] = True
            q.append((h - 1, x))
    for y in range(1, h - 1):
        if alpha_low_mask[y, 0] and not outside[y, 0]:
            outside[y, 0] = True
            q.append((y, 0))
        if w > 1 and alpha_low_mask[y, w - 1] and not outside[y, w - 1]:
            outside[y, w - 1] = True
            q.append((y, w - 1))
    while q:
        cy, cx = q.popleft()
        for dy, dx in ((-1, 0), (1, 0), (0, -1), (0, 1)):
            ny, nx = cy + dy, cx + dx
            if 0 <= ny < h and 0 <= nx < w and alpha_low_mask[ny, nx] and not outside[ny, nx]:
                outside[ny, nx] = True
                q.append((ny, nx))
    return outside


def _bbox_of_mask(mask: np.ndarray) -> tuple[int, int, int, int] | None:
    ys, xs = np.nonzero(mask)
    if len(ys) == 0:
        return None
    return int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1


def _normalized_silhouette_48(mask: np.ndarray, bbox: tuple[int, int, int, int]) -> np.ndarray:
    x0, y0, x1, y1 = bbox
    crop = (mask[y0:y1, x0:x1].astype(np.uint8)) * 255
    im = Image.fromarray(crop, mode="L").resize((48, 48), Image.Resampling.BILINEAR)
    return np.asarray(im, dtype=np.uint8) >= 128


def _iou_bool(a: np.ndarray, b: np.ndarray) -> float:
    inter = int(np.count_nonzero(a & b))
    union = int(np.count_nonzero(a | b))
    return float(inter / union) if union > 0 else 0.0


def _perimeter_mask(solid_mask: np.ndarray) -> np.ndarray:
    padded = np.pad(solid_mask, 1, mode="constant", constant_values=False)
    eroded4 = padded[:-2, 1:-1] & padded[2:, 1:-1] & padded[1:-1, :-2] & padded[1:-1, 2:]
    return solid_mask & (~eroded4)


def _adaptive_core_mask(solid_mask: np.ndarray, fg_bbox: tuple[int, int, int, int]) -> np.ndarray:
    fg_w = max(1, fg_bbox[2] - fg_bbox[0])
    fg_h = max(1, fg_bbox[3] - fg_bbox[1])
    k = max(3, min(15, int(round(min(fg_w, fg_h) * 0.05)) | 1))
    solid_img = Image.fromarray((solid_mask.astype(np.uint8)) * 255, mode="L")
    eroded = np.asarray(solid_img.filter(ImageFilter.MinFilter(k)), dtype=np.uint8) >= 128
    if int(np.count_nonzero(eroded)) >= 24:
        return eroded
    return solid_mask


def _measure_frame(path: Path, t: dict[str, Any]) -> dict[str, Any]:
    with Image.open(path) as im:
        mode = im.mode
        w, h = im.size
        rgba = np.asarray(im.convert("RGBA"), dtype=np.uint8)
    alpha = rgba[:, :, 3]
    rgb = rgba[:, :, :3]
    corners = [int(alpha[0, 0]), int(alpha[0, -1]), int(alpha[-1, 0]), int(alpha[-1, -1])]

    fg_clip = alpha > int(t.get("edge_clip_alpha_min", 16))
    fg_bbox = _bbox_of_mask(fg_clip)
    fg_mask = alpha > 128
    solid_mask = alpha >= 180
    fg_px = int(np.count_nonzero(fg_mask))
    solid_px = int(np.count_nonzero(solid_mask))

    if fg_bbox is None or fg_px == 0:
        return {
            "path": str(path), "name": path.name, "mode": mode, "size": [w, h],
            "corners": corners, "empty": True, "fg_px": 0, "solid_px": 0,
        }

    x0, y0, x1, y1 = fg_bbox
    fg_w, fg_h = x1 - x0, y1 - y0
    core_mask = _adaptive_core_mask(solid_mask if solid_px > 0 else fg_mask, fg_bbox)
    core_bbox = _bbox_of_mask(core_mask) or fg_bbox
    core_px = int(np.count_nonzero(core_mask))
    core_ys, core_xs = np.nonzero(core_mask)
    core_cy = float(core_ys.mean()) if len(core_ys) else float((y0 + y1) / 2.0)
    core_cx = float(core_xs.mean()) if len(core_xs) else float((x0 + x1) / 2.0)

    # Interior opacity + Lab color stats on core opaque pixels
    opaque_core = core_mask & (alpha >= 220)
    if int(np.count_nonzero(opaque_core)) < 16:
        opaque_core = alpha >= 200
    core_alpha_med = float(np.median(alpha[core_mask])) if core_px > 0 else 0.0
    if int(np.count_nonzero(opaque_core)) > 0:
        sample_rgb = rgb[opaque_core]
        lab = cie_lab(sample_rgb)
        l_vals, a_vals, b_vals = lab[:, 0], lab[:, 1], lab[:, 2]
        l_mean = float(np.mean(l_vals))
        a_mean = float(np.mean(a_vals))
        b_mean = float(np.mean(b_vals))
        c_mean = float(math.hypot(a_mean, b_mean))
        l_iqr = float(np.percentile(l_vals, 75) - np.percentile(l_vals, 25))
    else:
        l_mean = a_mean = b_mean = c_mean = l_iqr = 0.0

    # Fringe / Halo metrics
    low_a = int(t.get("soft_fringe_alpha_low", 4))
    high_a = int(t.get("soft_fringe_alpha_high", 180))
    soft_mask = (alpha >= low_a) & (alpha < high_a)
    soft_px = int(np.count_nonzero(soft_mask))
    perim_px = int(np.count_nonzero(_perimeter_mask(solid_mask if solid_px > 0 else fg_mask)))
    fringe_width = float(soft_px / max(1, perim_px))

    r_arr = rgb[:, :, 0].astype(np.int16)
    g_arr = rgb[:, :, 1].astype(np.int16)
    b_arr = rgb[:, :, 2].astype(np.int16)
    rgb_max = np.maximum(np.maximum(r_arr, g_arr), b_arr)
    rgb_min = np.minimum(np.minimum(r_arr, g_arr), b_arr)
    chroma_span = rgb_max - rgb_min

    wh_min = int(t.get("white_halo_rgb_min", 195))
    white_halo_px = int(np.count_nonzero(soft_mask & (rgb_min >= wh_min) & (chroma_span <= 32)))

    # Dorsal / upper perimeter red-orange halo bleed inside semi-transparent fringe
    dorsal_cut_y = y0 + int(round(0.65 * fg_h))
    dorsal_band = np.zeros_like(soft_mask)
    dorsal_band[y0:min(h, dorsal_cut_y), :] = True
    r_mg = int(t.get("dorsal_red_halo_r_minus_g", 26))
    r_min = int(t.get("dorsal_red_halo_r_min", 115))
    dorsal_red_halo_px = int(np.count_nonzero(
        soft_mask & dorsal_band & (r_arr >= r_min) & ((r_arr - g_arr) >= r_mg) & ((r_arr - b_arr) >= 18)
    ))

    # Enclosed opaque white pockets (e.g., background missed inside tail/leg loops)
    ew_min = int(t.get("enclosed_white_rgb_min", 236))
    ew_cmax = int(t.get("enclosed_white_chroma_max", 18))
    white_opaque_mask = (alpha >= 180) & (rgb_min >= ew_min) & (chroma_span <= ew_cmax)
    enclosed_white_px = 0
    if int(np.count_nonzero(white_opaque_mask)) >= 12:
        outside = _border_flood_bg(alpha < 32)
        for comp in _connected_components_8(white_opaque_mask):
            if comp["area"] < int(t.get("enclosed_white_warn_px", 18)):
                continue
            bx0, by0, bx1, by1 = comp["bbox"]
            # Check if enclosed inside non-outside pixels with a darker surrounding ring
            pad_x0, pad_y0 = max(0, bx0 - 2), max(0, by0 - 2)
            pad_x1, pad_y1 = min(w, bx1 + 2), min(h, by1 + 2)
            ring = outside[pad_y0:pad_y1, pad_x0:pad_x1]
            sub_rgbs = rgb[by0:by1, bx0:bx1]
            sub_mask = white_opaque_mask[by0:by1, bx0:bx1]
            flat_std = float(np.std(sub_rgbs[sub_mask])) if np.any(sub_mask) else 99.0
            flat_std_max = float(t.get("enclosed_white_flat_std_max", 9.5))
            if not np.any(ring) and flat_std <= flat_std_max:
                enclosed_white_px += comp["area"]

    # Foreground connectivity & micro-dust
    comps = _connected_components_8(alpha > 24)
    total_cc_area = sum(c["area"] for c in comps)
    dust_max = int(t.get("dust_max_area_px", 4))
    dust_count = sum(1 for c in comps[1:] if c["area"] <= dust_max)
    detached_fragments = [
        c for c in comps[1:]
        if c["area"] >= int(t.get("detached_fragment_min_px", 45))
        and (c["area"] / max(1, total_cc_area)) >= float(t.get("detached_fragment_min_ratio", 0.015))
    ]

    border_touch = {
        "top": bool(np.any(fg_clip[0, :])),
        "bottom": bool(np.any(fg_clip[-1, :])),
        "left": bool(np.any(fg_clip[:, 0])),
        "right": bool(np.any(fg_clip[:, -1])),
    }

    sil48 = _normalized_silhouette_48(alpha > 32, fg_bbox)

    return {
        "path": str(path),
        "name": path.name,
        "mode": mode,
        "size": [w, h],
        "corners": corners,
        "min_alpha": int(alpha.min()),
        "alpha0_px": int(np.count_nonzero(alpha == 0)),
        "empty": False,
        "fg_bbox": [x0, y0, x1, y1],
        "fg_w": fg_w,
        "fg_h": fg_h,
        "fg_px": fg_px,
        "solid_px": solid_px,
        "core_bbox": list(core_bbox),
        "core_w": core_bbox[2] - core_bbox[0],
        "core_h": core_bbox[3] - core_bbox[1],
        "core_px": core_px,
        "core_cx": round(core_cx, 2),
        "core_cy": round(core_cy, 2),
        "core_alpha_med": round(core_alpha_med, 1),
        "lab": [round(l_mean, 2), round(a_mean, 2), round(b_mean, 2)],
        "chroma": round(c_mean, 2),
        "l_iqr": round(l_iqr, 2),
        "soft_px": soft_px,
        "soft_ratio": round(soft_px / max(1, fg_px), 4),
        "perim_px": perim_px,
        "fringe_width": round(fringe_width, 3),
        "white_halo_px": white_halo_px,
        "white_halo_ratio": round(white_halo_px / max(1, fg_px), 4),
        "dorsal_red_halo_px": dorsal_red_halo_px,
        "enclosed_white_px": enclosed_white_px,
        "dust_count": dust_count,
        "detached_fragments": detached_fragments,
        "border_touch": border_touch,
        "_sil48": sil48,
        "_rgba": rgba,
    }


def _check_walk_gait(
    slots: dict[tuple[int, int], dict[str, Any]],
    t: dict[str, Any],
    anchor_w: float,
    anchor_h: float,
    foot_y_base: float,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Analyze Group 0 locomotion sequence (0_0..0_N) plus transition to 1_0."""
    walk_keys = sorted([k for k in slots if k[0] == 0 and not slots[k]["empty"]], key=lambda k: k[1])
    findings: list[dict[str, Any]] = []
    summary: dict[str, Any] = {"walk_frames": [slots[k]["name"] for k in walk_keys]}
    if len(walk_keys) < 2:
        return findings, summary

    areas = [slots[k]["fg_px"] for k in walk_keys]
    core_hs = [slots[k]["core_h"] for k in walk_keys]
    mean_area = float(np.mean(areas))
    area_cv = float(np.std(areas) / max(1.0, mean_area))
    core_h_span = float(max(core_hs) / max(1, min(core_hs)))
    summary["area_cv"] = round(area_cv, 4)
    summary["core_h_span"] = round(core_h_span, 4)

    if core_h_span > float(t.get("walk_core_h_span_max", 1.12)) or area_cv > float(t.get("walk_area_cv_max", 0.08)):
        findings.append({
            "slot": "0_*", "check": "walk_gait_coherence", "severity": "ERROR",
            "code": "WALK_BODY_SCALE_BREATHING",
            "detail": f"G0 walk body breathes across steps: area_cv={area_cv:.3f}, core_h_span={core_h_span:.3f}",
        })

    # Per-frame torso vs lower-leg stride offset
    # Bottom-planted tight crops (margin <= 2px across varying canvas heights) track height above planted feet;
    # fixed/padded canvases track absolute torso centroid vertically so floating/bobbing walk jumps are caught.
    tight_bottom_planted = (
        len({slots[k]["size"][1] for k in walk_keys}) > 1
        and all((slots[k]["size"][1] - slots[k]["fg_bbox"][3]) <= 2 for k in walk_keys)
    )
    leg_offsets: list[float] = []
    cys: list[float] = []
    for k in walk_keys:
        m = slots[k]
        rgba = m["_rgba"]
        alpha = rgba[:, :, 3] > 32
        x0, y0, x1, y1 = m["fg_bbox"]
        fh = max(1, y1 - y0)
        up_end = y0 + int(round(fh * 0.62))
        lo_start = y0 + int(round(fh * 0.68))
        up_ys, up_xs = np.nonzero(alpha[y0:up_end, x0:x1])
        lo_ys, lo_xs = np.nonzero(alpha[lo_start:y1, x0:x1])
        up_cx = float(up_xs.mean()) + x0 if len(up_xs) else m["core_cx"]
        lo_cx = float(lo_xs.mean()) + x0 if len(lo_xs) else up_cx
        leg_offsets.append((lo_cx - up_cx) / max(1.0, anchor_w))
        cy_ref = (m["core_cy"] - m["fg_bbox"][3]) if tight_bottom_planted else m["core_cy"]
        cys.append(cy_ref / max(1.0, anchor_h))

    # Normalize to common canvas (max w, max h) centered on bbox bottom-center for visual step IoU
    max_w = max(slots[k]["size"][0] for k in walk_keys)
    max_h = max(slots[k]["size"][1] for k in walk_keys)
    step_pairs = list(zip(walk_keys, walk_keys[1:])) + [(walk_keys[-1], walk_keys[0])]
    step_ious: list[float] = []
    leg_ious: list[float] = []
    max_dy = 0.0
    for idx_pair, (ka, kb) in enumerate(step_pairs):
        ma, mb = slots[ka], slots[kb]
        is_wrap = idx_pair == len(step_pairs) - 1
        # Place bottom-centered in common canvas to ignore minor canvas size differences
        def _placed(m: dict[str, Any]) -> tuple[np.ndarray, np.ndarray]:
            a = np.zeros((max_h, max_w), dtype=bool)
            l = np.zeros((max_h, max_w), dtype=np.float32)
            mw, mh = m["size"]
            ox = (max_w - mw) // 2
            oy = max_h - mh
            rg = m["_rgba"]
            a[oy:oy + mh, ox:ox + mw] = rg[:, :, 3] > 32
            l[oy:oy + mh, ox:ox + mw] = (
                0.299 * rg[:, :, 0] + 0.587 * rg[:, :, 1] + 0.114 * rg[:, :, 2]
            ) * (rg[:, :, 3] > 32)
            return a, l

        aa, la = _placed(ma)
        ab, lb = _placed(mb)
        fg_iou = _iou_bool(aa, ab)
        step_ious.append(fg_iou)
        # Lower 30% leg zone IoU
        y_leg = int(round(max_h * 0.70))
        leg_iou = _iou_bool(aa[y_leg:, :], ab[y_leg:, :])
        leg_ious.append(leg_iou)

        union_m = aa | ab
        luma_diff = float(np.mean(np.abs(la[union_m] - lb[union_m]))) if np.any(union_m) else 0.0

        ia = walk_keys.index(ka)
        ib = walk_keys.index(kb)
        dy_step = abs(cys[ib] - cys[ia])
        max_dy = max(max_dy, dy_step)

        if not is_wrap and fg_iou >= float(t.get("walk_dup_iou_min", 0.975)) and luma_diff <= float(t.get("walk_dup_luma_diff_max", 1.8)):
            findings.append({
                "slot": f"{ma['name']}->{mb['name']}", "check": "walk_gait_coherence", "severity": "ERROR",
                "code": "WALK_DUPLICATE_STUTTER_FRAME",
                "detail": f"Adjacent walk frames nearly identical (IoU={fg_iou:.3f}, dLuma={luma_diff:.2f})",
            })
        if fg_iou < float(t.get("walk_step_iou_min", 0.62)):
            findings.append({
                "slot": f"{ma['name']}->{mb['name']}", "check": "walk_gait_coherence", "severity": "ERROR",
                "code": "WALK_FRAME_DISCONTINUITY",
                "detail": f"Abrupt walk transition (IoU={fg_iou:.3f} < {t.get('walk_step_iou_min', 0.62)})",
            })
        if leg_iou < float(t.get("walk_leg_iou_min", 0.36)):
            findings.append({
                "slot": f"{ma['name']}->{mb['name']}", "check": "walk_gait_coherence", "severity": "ERROR",
                "code": "WALK_GAIT_LEG_SNAP",
                "detail": f"Lower-leg silhouette jumps abruptly (leg_IoU={leg_iou:.3f})",
            })
        if dy_step > float(t.get("walk_dy_max_ratio", 0.075)):
            findings.append({
                "slot": f"{ma['name']}->{mb['name']}", "check": "walk_gait_coherence", "severity": "ERROR",
                "code": "WALK_VERTICAL_BOB_JITTER",
                "detail": f"Vertical torso bounce dy={dy_step:.3f}*anchor_h exceeds {t.get('walk_dy_max_ratio', 0.075)}",
            })

    # Count high-frequency leg oscillation reversals across closed walk loop
    closed_offsets = leg_offsets + [leg_offsets[0]]
    diffs = [closed_offsets[i + 1] - closed_offsets[i] for i in range(len(walk_keys))]
    signs = [1 if d > 0.004 else (-1 if d < -0.004 else 0) for d in diffs]
    nz_signs = [s for s in signs if s != 0]
    reversals = sum(1 for i in range(len(nz_signs)) if nz_signs[i] != nz_signs[(i + 1) % len(nz_signs)]) if len(nz_signs) >= 2 else 0
    excursion = float(max(leg_offsets) - min(leg_offsets))
    summary["leg_reversals"] = reversals
    summary["leg_stride_excursion"] = round(excursion, 4)
    summary["max_step_dy"] = round(max_dy, 4)
    summary["min_step_iou"] = round(min(step_ious), 4)

    if reversals > int(t.get("walk_leg_reversals_max_per_cycle", 3)):
        findings.append({
            "slot": "0_*", "check": "walk_gait_coherence", "severity": "ERROR",
            "code": "WALK_GAIT_LEG_JITTER",
            "detail": f"Erratic leg-stride direction reversals ({reversals} > {t.get('walk_leg_reversals_max_per_cycle', 3)}) in G0 cycle",
        })
    if len(walk_keys) >= 4 and excursion < float(t.get("walk_min_stride_excursion", 0.015)):
        findings.append({
            "slot": "0_*", "check": "walk_gait_coherence", "severity": "WARN",
            "code": "WALK_STIFF_NO_STRIDE",
            "detail": f"Very weak lower-leg stride excursion ({excursion:.4f} < {t.get('walk_min_stride_excursion', 0.015)})",
        })

    # Check transition continuity from Group 0 mean into 1_0
    if (1, 0) in slots and not slots[(1, 0)]["empty"]:
        m10 = slots[(1, 0)]
        g0_sqrt_area = math.sqrt(mean_area)
        s10_ratio = math.sqrt(m10["fg_px"]) / max(1.0, g0_sqrt_area)
        summary["g0_to_1_0_scale_ratio"] = round(s10_ratio, 4)
        max_diff = float(t.get("walk_to_stand_scale_diff_max", 0.12))
        if abs(s10_ratio - 1.0) > max_diff:
            findings.append({
                "slot": "1_0", "check": "walk_gait_coherence", "severity": "ERROR",
                "code": "WALK_TO_1_0_SCALE_JUMP",
                "detail": f"1_0 scale ratio vs G0 mean is {s10_ratio:.3f} (outside 1.0+-{max_diff:.2f})",
            })
    return findings, summary


def _render_contact_sheet(
    out_path: Path,
    slots: dict[tuple[int, int], dict[str, Any]],
    findings: list[dict[str, Any]],
) -> None:
    """Render visual contact sheet highlighting flagged slots (falls back to sample grid if zero flags)."""
    by_slot: dict[str, list[dict[str, Any]]] = {}
    for item in findings:
        s = item["slot"]
        by_slot.setdefault(s, []).append(item)

    selected: list[tuple[tuple[int, int], dict[str, Any], str]] = []
    for k in sorted(slots):
        m = slots[k]
        fs = by_slot.get(m["name"], [])
        if fs:
            top = sorted(fs, key=lambda r: (0 if r["severity"] == "ERROR" else 1))[0]
            selected.append((k, m, f"{top['severity']}: {top['code']}"))

    if not selected:
        for k in sorted(slots)[:24]:
            selected.append((k, slots[k], "PASS"))
    selected = selected[:36]
    cols = 4
    cell_w, cell_h = 300, 250
    rows = max(1, (len(selected) + cols - 1) // cols)
    canvas = Image.new("RGB", (cols * cell_w, rows * cell_h), (26, 28, 34))
    draw = ImageDraw.Draw(canvas)
    for idx, (_k, m, label) in enumerate(selected):
        r, c = divmod(idx, cols)
        x0, y0 = c * cell_w, r * cell_h
        is_err = label.startswith("ERROR")
        is_warn = label.startswith("WARN")
        border = (220, 68, 68) if is_err else ((230, 175, 55) if is_warn else (70, 180, 105))
        draw.rectangle([x0 + 4, y0 + 4, x0 + cell_w - 5, y0 + cell_h - 5], outline=border, width=2)
        if not m["empty"]:
            rgba = m["_rgba"]
            im = Image.fromarray(rgba, mode="RGBA")
            im.thumbnail((cell_w - 24, cell_h - 56), Image.Resampling.LANCZOS)
            bg = Image.new("RGBA", im.size, (38, 42, 50, 255))
            comp = Image.alpha_composite(bg, im).convert("RGB")
            canvas.paste(comp, (x0 + (cell_w - im.width) // 2, y0 + 10))
        draw.text((x0 + 12, y0 + cell_h - 40), f"{m['name']}  ({m['size'][0]}x{m['size'][1]})", fill=(235, 240, 245))
        draw.text((x0 + 12, y0 + cell_h - 22), label[:38], fill=border)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path)


def run_audit(
    unit_dir: Path,
    profile_name: str = "creature-full-def",
    tier: str = "3x",
    identity: str | None = None,
    native_frames_dir: Path | None = None,
    def_json_path: Path | None = None,
    report_out: Path | None = None,
    contact_sheet_out: Path | None = None,
    strict_warn: bool = False,
    tool_root: Path | None = None,
) -> tuple[dict[str, Any], int]:
    """Run all profile-enabled Completion QA checks on ``unit_dir`` and return (report, exit_code)."""
    if not unit_dir.is_dir():
        raise CompletionQAError(f"UNIT_DIR_NOT_FOUND: {unit_dir}")
    standards, std_path, std_sha = load_standards(tool_root)
    profiles = standards["profiles"]
    if profile_name not in profiles:
        raise CompletionQAError(f"UNKNOWN_PROFILE: {profile_name} (available: {sorted(profiles)})")
    profile = profiles[profile_name]
    t = dict(profile.get("thresholds") or {})
    enabled = set(profile.get("enabled_checks") or [])

    findings: list[dict[str, Any]] = []
    png_files = sorted([p for p in unit_dir.iterdir() if p.is_file() and p.suffix.lower() == ".png"], key=lambda p: p.name)
    slots: dict[tuple[int, int], dict[str, Any]] = {}
    stray_pngs: list[str] = []

    for p in png_files:
        m = CANONICAL_RE.match(p.name)
        if not m:
            stray_pngs.append(p.name)
            continue
        key = (int(m.group("group")), int(m.group("frame")))
        slots[key] = _measure_frame(p, t)

    if "naming_and_slot_completeness" in enabled:
        for sname in stray_pngs:
            findings.append({
                "slot": sname, "check": "naming_and_slot_completeness", "severity": "ERROR",
                "code": "NON_CANONICAL_PNG_NAME", "detail": f"File does not match <group>_<frame>.png: {sname}",
            })

    native_metrics: dict[tuple[int, int], dict[str, Any]] = {}
    expected_slots: set[tuple[int, int]] = set()
    owner_map: dict[tuple[int, int], tuple[int, int]] = {}
    geom_map: dict[tuple[int, int], dict[str, Any]] = {}

    if def_json_path is None and native_frames_dir and native_frames_dir.is_dir():
        unit_id = (identity or unit_dir.name).upper()
        cp_dir = native_frames_dir.parent.parent / "checkpoints"
        if cp_dir.is_dir():
            cands = sorted(cp_dir.glob(f"def_{unit_id}__*.json"))
            if cands:
                def_json_path = cands[0]

    if def_json_path and def_json_path.is_file():
        d_slots, d_owners, d_geom = parse_def_slots(def_json_path)
        expected_slots |= d_slots
        owner_map.update(d_owners)
        geom_map.update(d_geom)
    if native_frames_dir and native_frames_dir.is_dir():
        populate_expected = not expected_slots
        for np_path in sorted(native_frames_dir.glob("*.png")):
            nm = CANONICAL_RE.match(np_path.name)
            if not nm:
                continue
            nk = (int(nm.group("group")), int(nm.group("frame")))
            if populate_expected:
                expected_slots.add(nk)
            native_metrics[nk] = _measure_frame(np_path, t)

    def _native_for(slot_key: tuple[int, int]) -> dict[str, Any] | None:
        owner_key = owner_map.get(slot_key, slot_key)
        return native_metrics.get(owner_key) or native_metrics.get(slot_key)

    if "naming_and_slot_completeness" in enabled and expected_slots:
        missing = sorted(expected_slots - set(slots))
        extra = sorted(set(slots) - expected_slots)
        for g, f in missing:
            findings.append({
                "slot": f"{g}_{f}.png", "check": "naming_and_slot_completeness", "severity": "ERROR",
                "code": "MISSING_OFFICIAL_SLOT", "detail": f"Expected slot {g}_{f}.png is missing",
            })
        for g, f in extra:
            findings.append({
                "slot": f"{g}_{f}.png", "check": "naming_and_slot_completeness", "severity": "WARN",
                "code": "EXTRA_UNLISTED_SLOT", "detail": f"Slot {g}_{f}.png not present in official slot set",
            })

    non_empty = [(k, v) for k, v in sorted(slots.items()) if not v["empty"]]
    if not non_empty:
        findings.append({
            "slot": "*", "check": "naming_and_slot_completeness", "severity": "ERROR",
            "code": "NO_VALID_FRAMES", "detail": f"No non-empty canonical PNG frames found in {unit_dir}",
        })
        non_empty = []

    # Anchor statistics (standing/walk groups first, else all non-empty frames)
    anchor_groups = set(t.get("anchor_groups", [2, 0]))
    prone_groups = set(t.get("prone_or_death_groups", [5, 6]))
    turning_groups = set(t.get("turning_transition_groups", [7, 8, 9, 10]))

    anchor_items = [(k, v) for k, v in non_empty if k[0] in anchor_groups] or non_empty
    anchor_fg_area = float(np.median([v["fg_px"] for _, v in anchor_items])) if anchor_items else 1.0
    anchor_core_area = float(np.median([v["core_px"] for _, v in anchor_items])) if anchor_items else 1.0
    anchor_w = float(np.median([v["fg_w"] for _, v in anchor_items])) if anchor_items else 1.0
    anchor_h = float(np.median([v["fg_h"] for _, v in anchor_items])) if anchor_items else 1.0
    foot_y_base = float(np.median([v["fg_bbox"][3] for _, v in anchor_items])) if anchor_items else 0.0

    # Baseline Lab & fringe widths computed across all non-empty frames (median resists outliers)
    all_labs = np.array([v["lab"] for _, v in non_empty], dtype=np.float64) if non_empty else np.zeros((1, 3))
    base_l, base_a, base_b = [float(x) for x in np.median(all_labs, axis=0)]
    base_chroma = float(np.median([v["chroma"] for _, v in non_empty])) if non_empty else 0.0
    median_fringe_w = float(np.median([v["fringe_width"] for _, v in non_empty])) if non_empty else 1.0
    median_soft_px = float(np.median([v["soft_px"] for _, v in non_empty])) if non_empty else 1.0
    median_dorsal_red = float(np.median([v["dorsal_red_halo_px"] for _, v in non_empty])) if non_empty else 0.0

    # Native scale baseline ratio from anchor frames
    nat_scale_samples = []
    for k, v in anchor_items:
        nm_anchor = _native_for(k)
        if nm_anchor and not nm_anchor["empty"] and nm_anchor["fg_px"] > 0:
            nat_scale_samples.append(math.sqrt(v["fg_px"] / nm_anchor["fg_px"]))
    anchor_nat_scale = float(np.median(nat_scale_samples)) if nat_scale_samples else None

    # Anchor silhouette for intra-unit facing check (prefer standing 2_0, else walk 0_0)
    facing_anchor_key = next((k for k, _ in non_empty if k == (2, 0)), non_empty[0][0] if non_empty else None)
    facing_anchor_sil = slots[facing_anchor_key]["_sil48"] if facing_anchor_key in slots else None

    per_frame_metrics: list[dict[str, Any]] = []

    for k, m in sorted(slots.items()):
        sname = m["name"]
        if m["empty"]:
            findings.append({
                "slot": sname, "check": "alpha_integrity", "severity": "ERROR",
                "code": "EMPTY_TRANSPARENT_FRAME", "detail": "Frame has zero opaque foreground pixels",
            })
            continue

        frame_flags: list[str] = []

        nat_m = _native_for(k)
        def_g = geom_map.get(k) or geom_map.get(owner_map.get(k, k))

        # 1. Geometry alignment
        if "geometry_alignment" in enabled:
            w, h = m["size"]
            if tier == "3x" and (w % 3 != 0 or h % 3 != 0):
                code = "CANVAS_NOT_3X_MULTIPLE"
                frame_flags.append(code)
                findings.append({
                    "slot": sname, "check": "geometry_alignment", "severity": "ERROR",
                    "code": code, "detail": f"3X tier canvas {w}x{h} is not divisible by 3",
                })
            is_tight_crop = False
            if nat_m and not nat_m["empty"]:
                nw, nh = nat_m["size"]
                nat_crop = (def_g or {}).get("crop")
                full_match = (w, h) == (nw * 3, nh * 3)
                crop_match = bool(nat_crop and (w, h) == (int(nat_crop[0]) * 3, int(nat_crop[1]) * 3))
                # Tight-cropped 3X creatures fit tightly to visible silhouette; full-canvas assets match nw*3 x nh*3
                if tier == "3x" and not full_match and not crop_match:
                    if nat_crop:
                        is_tight_crop = w < nw * 3 or h < nh * 3
                    else:
                        is_tight_crop = w < nw * 2.5 or h < nh * 2.5
                    if not is_tight_crop:
                        code = "SIZE_MISMATCH_VS_NATIVE_3X"
                        frame_flags.append(code)
                        findings.append({
                            "slot": sname, "check": "geometry_alignment", "severity": "ERROR",
                            "code": code, "detail": f"Expected {nw*3}x{nh*3} (3x native {nw}x{nh}), got {w}x{h}",
                        })
                elif crop_match and not full_match:
                    is_tight_crop = True
                if not is_tight_crop:
                    nat_touch = nat_m["border_touch"]
                    for side, touched in m["border_touch"].items():
                        if touched and not nat_touch[side]:
                            code = f"EDGE_CLIP_{side.upper()}"
                            frame_flags.append(code)
                            findings.append({
                                "slot": sname, "check": "geometry_alignment", "severity": "ERROR",
                                "code": code, "detail": f"Foreground clips {side} canvas edge (native does not)",
                            })
            elif tier == "master":
                for side, touched in m["border_touch"].items():
                    if touched:
                        findings.append({
                            "slot": sname, "check": "geometry_alignment", "severity": "WARN",
                            "code": f"MASTER_EDGE_TOUCH_{side.upper()}",
                            "detail": f"Uncropped master touches {side} border (verify no unintended crop)",
                        })

        # 2. Alpha integrity
        if "alpha_integrity" in enabled:
            if m["mode"] != "RGBA":
                findings.append({
                    "slot": sname, "check": "alpha_integrity", "severity": "ERROR",
                    "code": "NOT_RGBA_32BIT", "detail": f"Expected RGBA PNG, got {m['mode']}",
                })
            if bool(t.get("full_bleed_opaque", False)):
                min_req = int(t.get("min_alpha_required", 255))
                if m.get("min_alpha", 0) < min_req or m.get("alpha0_px", 0) > 0:
                    findings.append({
                        "slot": sname, "check": "alpha_integrity", "severity": "ERROR",
                        "code": "FULLBLEED_TRANSPARENT_GAP",
                        "detail": f"Full-bleed UI plate requires alpha>={min_req} across full canvas; got min_alpha={m.get('min_alpha')}, alpha0_px={m.get('alpha0_px')}",
                    })
            elif max(m["corners"]) > int(t.get("corner_alpha_max", 0)):
                findings.append({
                    "slot": sname, "check": "alpha_integrity", "severity": "ERROR",
                    "code": "NON_TRANSPARENT_CORNER", "detail": f"Corner alpha={m['corners']} > {t.get('corner_alpha_max', 0)}",
                })
            if m["core_alpha_med"] < float(t.get("core_median_alpha_min", 225)):
                findings.append({
                    "slot": sname, "check": "alpha_integrity", "severity": "ERROR",
                    "code": "TRANSLUCENT_INTERIOR_CORE", "detail": f"Core median alpha={m['core_alpha_med']} < {t.get('core_median_alpha_min', 225)}",
                })
            ew_px = m["enclosed_white_px"]
            if ew_px >= int(t.get("enclosed_white_error_px", 45)):
                findings.append({
                    "slot": sname, "check": "alpha_integrity", "severity": "ERROR",
                    "code": "ENCLOSED_WHITE_POCKET", "detail": f"Enclosed opaque white background pocket area={ew_px}px",
                })
            elif ew_px >= int(t.get("enclosed_white_warn_px", 18)):
                findings.append({
                    "slot": sname, "check": "alpha_integrity", "severity": "WARN",
                    "code": "ENCLOSED_WHITE_POCKET_SMALL", "detail": f"Possible enclosed white background pocket area={ew_px}px",
                })
            if m["dust_count"] > int(t.get("dust_warn_count", 6)):
                findings.append({
                    "slot": sname, "check": "alpha_integrity", "severity": "WARN",
                    "code": "ISOLATED_ALPHA_DUST", "detail": f"{m['dust_count']} isolated micro-specks <=4px",
                })

        # 3. Halo & dorsal/spine colored bleed
        if "halo_edge_contamination" in enabled:
            fw = m["fringe_width"]
            sr = m["soft_ratio"]
            wh_r = m["white_halo_ratio"]
            dr_px = m["dorsal_red_halo_px"]
            mult_fw = fw / max(0.4, median_fringe_w)
            mult_soft = m["soft_px"] / max(1.0, median_soft_px)
            if sr >= float(t.get("soft_fringe_ratio_error", 0.135)) or fw >= float(t.get("fringe_width_error_px", 3.4)) or (mult_fw >= float(t.get("fringe_vs_unit_median_mult_error", 1.85)) and m["soft_px"] >= 1800):
                findings.append({
                    "slot": sname, "check": "halo_edge_contamination", "severity": "ERROR",
                    "code": "EXCESS_EDGE_HALO_FRINGE",
                    "detail": f"soft_px={m['soft_px']} ({sr:.3f}), fringe_w={fw:.2f}px (unit_med={median_fringe_w:.2f}px)",
                })
            elif sr >= float(t.get("soft_fringe_ratio_warn", 0.085)) or fw >= float(t.get("fringe_width_warn_px", 2.4)):
                findings.append({
                    "slot": sname, "check": "halo_edge_contamination", "severity": "WARN",
                    "code": "ELEVATED_EDGE_FRINGE",
                    "detail": f"soft_px={m['soft_px']} ({sr:.3f}), fringe_w={fw:.2f}px",
                })
            if wh_r >= float(t.get("white_halo_ratio_error", 0.035)):
                findings.append({
                    "slot": sname, "check": "halo_edge_contamination", "severity": "ERROR",
                    "code": "BRIGHT_WHITE_HALO", "detail": f"White mist fringe ratio={wh_r:.3f} ({m['white_halo_px']}px)",
                })
            elif wh_r >= float(t.get("white_halo_ratio_warn", 0.015)):
                findings.append({
                    "slot": sname, "check": "halo_edge_contamination", "severity": "WARN",
                    "code": "BRIGHT_WHITE_HALO_WARN", "detail": f"White mist fringe ratio={wh_r:.3f} ({m['white_halo_px']}px)",
                })
            dorsal_err_px = int(t.get("dorsal_red_halo_error_px", 240))
            dorsal_warn_px = int(t.get("dorsal_red_halo_warn_px", 120))
            dorsal_mult = float(t.get("dorsal_red_halo_vs_median_mult", 1.9))
            if dr_px >= dorsal_err_px and (dr_px >= dorsal_mult * max(35.0, median_dorsal_red) or mult_soft >= 1.55):
                findings.append({
                    "slot": sname, "check": "halo_edge_contamination", "severity": "ERROR",
                    "code": "DORSAL_SPINE_RED_HALO",
                    "detail": f"Dorsal semi-transparent red halo={dr_px}px (unit_med={median_dorsal_red:.0f}px, soft={m['soft_px']})",
                })
            elif dr_px >= dorsal_warn_px and dr_px >= 1.5 * max(30.0, median_dorsal_red):
                findings.append({
                    "slot": sname, "check": "halo_edge_contamination", "severity": "WARN",
                    "code": "DORSAL_SPINE_RED_HALO_WARN",
                    "detail": f"Dorsal semi-transparent red halo={dr_px}px (unit_med={median_dorsal_red:.0f}px)",
                })

        # 4. Body scale normalization
        scale_lin = math.sqrt(m["fg_px"] / max(1.0, anchor_fg_area))
        core_scale_lin = math.sqrt(m["core_px"] / max(1.0, anchor_core_area))
        nat_scale_norm: float | None = None
        if nat_m and not nat_m["empty"] and nat_m["fg_px"] > 0 and anchor_nat_scale:
            cur_nat_s = math.sqrt(m["fg_px"] / nat_m["fg_px"])
            nat_scale_norm = cur_nat_s / anchor_nat_scale

        if "body_scale_normalization" in enabled:
            is_prone = k[0] in prone_groups
            if k[0] in anchor_groups:
                s_min, s_max = float(t.get("scale_linear_min_upright", 0.78)), float(t.get("scale_linear_max_upright", 1.15))
            else:
                s_min, s_max = float(t.get("scale_linear_min_attack", 0.74)), float(t.get("scale_linear_max_attack", 1.18))
            if scale_lin > s_max or core_scale_lin > s_max + 0.03:
                findings.append({
                    "slot": sname, "check": "body_scale_normalization", "severity": "ERROR",
                    "code": "BODY_SCALE_BLOATED",
                    "detail": f"Linear body scale={scale_lin:.3f}x anchor (fg={m['fg_px']}, bbox={m['fg_w']}x{m['fg_h']}) > {s_max:.2f}",
                })
            elif not is_prone and (scale_lin < s_min or core_scale_lin < s_min - 0.03):
                findings.append({
                    "slot": sname, "check": "body_scale_normalization", "severity": "ERROR",
                    "code": "BODY_SCALE_SHRUNK",
                    "detail": f"Linear body scale={scale_lin:.3f}x anchor (fg={m['fg_px']}, bbox={m['fg_w']}x{m['fg_h']}) < {s_min:.2f}",
                })
            if nat_scale_norm is not None:
                n_min, n_max = float(t.get("scale_native_norm_min", 0.85)), float(t.get("scale_native_norm_max", 1.15))
                if nat_scale_norm > n_max or nat_scale_norm < n_min:
                    findings.append({
                        "slot": sname, "check": "body_scale_normalization", "severity": "ERROR",
                        "code": "SCALE_DRIFT_VS_NATIVE",
                        "detail": f"Normalized scale vs 1999 native={nat_scale_norm:.3f} (allowed [{n_min:.2f}, {n_max:.2f}])",
                    })

        # 5. Color tone & luminance consistency
        dl = m["lab"][0] - base_l
        da = m["lab"][1] - base_a
        db = m["lab"][2] - base_b
        de = math.sqrt(dl * dl + da * da + db * db)
        if "color_tone_luminance_consistency" in enabled:
            if abs(dl) > float(t.get("color_delta_l_error", 7.2)) or de > float(t.get("color_delta_e_error", 9.8)):
                findings.append({
                    "slot": sname, "check": "color_tone_luminance_consistency", "severity": "ERROR",
                    "code": "COLOR_TONE_OR_LUMA_DRIFT",
                    "detail": f"CIE dL={dl:+.2f}, da={da:+.2f}, db={db:+.2f}, dE={de:.2f} vs unit median Lab=[{base_l:.1f},{base_a:.1f},{base_b:.1f}]",
                })
            elif abs(dl) > float(t.get("color_delta_l_warn", 4.8)) or de > float(t.get("color_delta_e_warn", 6.5)):
                findings.append({
                    "slot": sname, "check": "color_tone_luminance_consistency", "severity": "WARN",
                    "code": "COLOR_TONE_SHIFT_WARN",
                    "detail": f"CIE dL={dl:+.2f}, dE={de:.2f} vs unit median",
                })
            chroma_rel = abs(m["chroma"] - base_chroma) / max(1.0, base_chroma)
            if chroma_rel > float(t.get("color_chroma_rel_warn", 0.25)):
                findings.append({
                    "slot": sname, "check": "color_tone_luminance_consistency", "severity": "WARN",
                    "code": "CHROMA_SATURATION_DRIFT",
                    "detail": f"Chroma={m['chroma']:.1f} vs unit median={base_chroma:.1f} (rel={chroma_rel:.2f})",
                })

        # 6. Limb completeness & facing orientation
        if "limb_completeness_and_orientation" in enabled:
            for frag in m["detached_fragments"]:
                findings.append({
                    "slot": sname, "check": "limb_completeness_and_orientation", "severity": "ERROR",
                    "code": "DETACHED_LIMB_OR_FRAGMENT",
                    "detail": f"Detached component area={frag['area']}px bbox={frag['bbox']}",
                })
            if nat_m and not nat_m["empty"] and anchor_nat_scale:
                expected_fg = nat_m["fg_px"] * (anchor_nat_scale ** 2)
                rel_cov = m["fg_px"] / max(1.0, expected_fg)
                if rel_cov < float(t.get("silhouette_deficit_vs_native_min", 0.62)):
                    findings.append({
                        "slot": sname, "check": "limb_completeness_and_orientation", "severity": "ERROR",
                        "code": "POSSIBLE_MISSING_LIMB_OR_TAIL",
                        "detail": f"Foreground coverage={rel_cov:.3f} of expected native*anchor^2",
                    })
                nat_sil = nat_m["_sil48"]
                iou_direct = _iou_bool(m["_sil48"], nat_sil)
                iou_flip = _iou_bool(np.fliplr(m["_sil48"]), nat_sil)
                if iou_flip > iou_direct + float(t.get("orientation_flip_iou_margin", 0.06)) and iou_flip >= float(t.get("orientation_flip_iou_min", 0.48)):
                    findings.append({
                        "slot": sname, "check": "limb_completeness_and_orientation", "severity": "ERROR",
                        "code": "HORIZONTAL_ORIENTATION_REVERSED_VS_NATIVE",
                        "detail": f"Sprite aligns better mirrored vs native (IoU_flip={iou_flip:.3f} > IoU_direct={iou_direct:.3f})",
                    })
            elif facing_anchor_sil is not None and k[0] not in turning_groups and k[0] not in prone_groups:
                iou_direct = _iou_bool(m["_sil48"], facing_anchor_sil)
                iou_flip = _iou_bool(np.fliplr(m["_sil48"]), facing_anchor_sil)
                if iou_flip > iou_direct + 0.14 and iou_flip >= 0.52:
                    findings.append({
                        "slot": sname, "check": "limb_completeness_and_orientation", "severity": "ERROR",
                        "code": "HORIZONTAL_ORIENTATION_REVERSED_VS_ANCHOR",
                        "detail": f"Sprite appears horizontally reversed vs anchor (IoU_flip={iou_flip:.3f} > IoU_direct={iou_direct:.3f})",
                    })

        per_frame_metrics.append({
            "slot": sname,
            "size": m["size"],
            "fg_px": m["fg_px"],
            "core_px": m["core_px"],
            "fg_bbox": m["fg_bbox"],
            "scale_lin": round(scale_lin, 4),
            "nat_scale_norm": round(nat_scale_norm, 4) if nat_scale_norm is not None else None,
            "soft_px": m["soft_px"],
            "fringe_width": m["fringe_width"],
            "dorsal_red_halo_px": m["dorsal_red_halo_px"],
            "enclosed_white_px": m["enclosed_white_px"],
            "lab": m["lab"],
            "delta_l": round(dl, 2),
            "delta_e": round(de, 2),
        })

    walk_summary: dict[str, Any] = {}
    if "walk_gait_coherence" in enabled:
        walk_findings, walk_summary = _check_walk_gait(slots, t, anchor_w, anchor_h, foot_y_base)
        findings.extend(walk_findings)

    err_count = sum(1 for f in findings if f["severity"] == "ERROR")
    warn_count = sum(1 for f in findings if f["severity"] == "WARN")
    passed = (err_count == 0) and ((not strict_warn) or warn_count == 0)
    status = "PASS" if passed else ("FAIL" if err_count > 0 else "WARN_FAIL")

    report = {
        "schema": REPORT_SCHEMA,
        "utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "standards_library": {
            "path": str(std_path),
            "sha256": std_sha,
            "version": standards.get("library_version"),
            "profile": profile_name,
        },
        "target": {
            "unit_dir": str(unit_dir),
            "identity": identity or unit_dir.name,
            "tier": tier,
            "native_frames_dir": str(native_frames_dir) if native_frames_dir else None,
            "def_json_path": str(def_json_path) if def_json_path else None,
            "frames_checked": len(slots),
        },
        "anchor_baseline": {
            "fg_area": round(anchor_fg_area, 1),
            "core_area": round(anchor_core_area, 1),
            "lab_median": [round(base_l, 2), round(base_a, 2), round(base_b, 2)],
            "fringe_width_median": round(median_fringe_w, 3),
            "dorsal_red_halo_median": round(median_dorsal_red, 1),
            "anchor_native_scale": round(anchor_nat_scale, 4) if anchor_nat_scale else None,
        },
        "walk_gait_summary": walk_summary,
        "summary": {
            "status": status,
            "passed": passed,
            "error_count": err_count,
            "warn_count": warn_count,
        },
        "findings": findings,
        "frames": per_frame_metrics,
        "advisory": "Automated QA audit only; never substitutes for human aesthetic inspection or in-game verification.",
    }

    if contact_sheet_out is not None:
        _render_contact_sheet(contact_sheet_out, slots, findings)
    if report_out is not None:
        report_out.parent.mkdir(parents=True, exist_ok=True)
        report_out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return report, (0 if passed else 1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="H3TierExport completion-qa",
        description="Run H3TierExport post-completion asset QA standards against a unit folder.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_cat = sub.add_parser("catalog", help="List available completion QA profiles and expandable rules.")
    p_cat.add_argument("--tool-root", type=Path, default=None)

    p_aud = sub.add_parser("audit", help="Audit a completed unit directory.")
    p_aud.add_argument("--unit-dir", type=Path, required=True, help="Directory containing <group>_<frame>.png assets")
    p_aud.add_argument("--profile", default="creature-full-def", help="Standards profile ID")
    p_aud.add_argument("--tier", choices=("3x", "master"), default="3x")
    p_aud.add_argument("--identity", default=None)
    p_aud.add_argument("--native-frames-dir", type=Path, default=None, help="Optional native 1999 1X PNG directory")
    p_aud.add_argument("--def-json", type=Path, default=None, help="Optional DEF JSON descriptor for expected slots")
    p_aud.add_argument("--report-out", type=Path, default=None, help="Optional path to save JSON QA report")
    p_aud.add_argument("--contact-sheet-out", type=Path, default=None, help="Optional path to save flagged contact sheet")
    p_aud.add_argument("--strict-warn", action="store_true", help="Exit 1 on WARN findings as well as ERROR")
    p_aud.add_argument("--tool-root", type=Path, default=None)

    args = parser.parse_args(argv)
    try:
        if args.subcommand == "catalog":
            standards, std_path, std_sha = load_standards(args.tool_root)
            print(json.dumps({
                "schema": standards["schema"],
                "library_version": standards["library_version"],
                "path": str(std_path),
                "sha256": std_sha,
                "rule_categories": standards["rule_categories"],
                "profiles": {k: {"zh_name": v["zh_name"], "enabled_checks": v["enabled_checks"]}
                             for k, v in standards["profiles"].items()},
            }, ensure_ascii=False, indent=2))
            return 0

        report, code = run_audit(
            unit_dir=args.unit_dir,
            profile_name=args.profile,
            tier=args.tier,
            identity=args.identity,
            native_frames_dir=args.native_frames_dir,
            def_json_path=args.def_json,
            report_out=args.report_out,
            contact_sheet_out=args.contact_sheet_out,
            strict_warn=args.strict_warn,
            tool_root=args.tool_root,
        )
        print(json.dumps({
            "schema": report["schema"],
            "identity": report["target"]["identity"],
            "profile": report["standards_library"]["profile"],
            "tier": report["target"]["tier"],
            "frames_checked": report["target"]["frames_checked"],
            "summary": report["summary"],
            "walk_gait_summary": report["walk_gait_summary"],
            "report_out": str(args.report_out) if args.report_out else None,
            "contact_sheet_out": str(args.contact_sheet_out) if args.contact_sheet_out else None,
            "top_findings": report["findings"][:25],
        }, ensure_ascii=False, indent=2))
        return code
    except CompletionQAError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
