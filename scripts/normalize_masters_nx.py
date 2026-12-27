#!/usr/bin/env python3
"""In-place N*x master canonicalizer for H3 codex-master assets.

Rules:
- Strictly skips excluded folders: 生物, 魔法/动态魔法及特效, 前期数据, 抓图生图工具.
- Matches against official 1X LOD dimensions (full canvas or crop).
- Downsamples ONLY (never upscales) to exact 3x-divisible integer tiers:
    1X max <= 96px  -> 12x (fallback 9x -> 6x -> 3x)
    1X max <= 128px -> 9x  (fallback 6x -> 3x)
    1X max <= 384px -> 6x  (fallback 3x)
    1X max >  384px -> 3x
- Assets < 3x or with aspect-ratio mismatch > 5% (neither canvas nor crop) are
  NEVER forced or modified; they are logged to needs_gpt_redraw_20261201.csv/.json.
- Uses premultiplied-alpha Lanczos3 resampling to prevent dark halos on transparent edges.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
import json
import os
from pathlib import Path
import re
import struct
import sys
import time
from typing import Any

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
from native_h3_io import mapped_lod, payload
from build_official_def_frame_map import parse_def

PROD_TOP = {
    "00.\u5b8c\u7f8e\u7684",  # 00.新素材
    "\u5730\u56fe",            # 地图
    "\u5efa\u7b51",            # 建筑
    "\u754c\u9762",            # 界面
    "\u9b54\u6cd5",            # 魔法
}
SKIP_MAGIC_SUB = "\u52a8\u6001\u9b54\u6cd5\u53ca\u7279\u6548"  # 动态魔法及特效

RE_GF = re.compile(r"^(\d+)_(\d+)$")
RE_DEF_EXACT = re.compile(r"^def_(.+?)_(\d+)_(\d+)", re.IGNORECASE)
RE_DEF_GF = re.compile(r"^(.+?)[-_]g(\d+)[-_]f(\d+)", re.IGNORECASE)
RE_DEF_US = re.compile(r"^(.+?)_(\d+)_(\d+)(?:_|$)", re.IGNORECASE)


def load_official_dims(lod_dir: Path):
    pcx_dims: dict[str, tuple[int, int]] = {}
    def_canvas: dict[str, tuple[int, int]] = {}
    def_slots: dict[tuple[str, int, int], tuple[int, int, int, int]] = {}
    for lod_name in ("H3bitmap.lod", "H3sprite.lod", "H3ab_bmp.lod", "H3ab_spr.lod"):
        lp = lod_dir / lod_name
        if not lp.is_file():
            continue
        with mapped_lod(lp) as lod:
            for e in lod.entries:
                nm = e["name"].upper()
                if nm.endswith(".PCX"):
                    raw = payload(e)
                    if len(raw) >= 12:
                        _, w, h = struct.unpack_from("<III", raw)
                        if 0 < w <= 8192 and 0 < h <= 8192:
                            pcx_dims[nm[:-4]] = (w, h)
                elif nm.endswith(".DEF"):
                    raw = payload(e)
                    try:
                        p = parse_def(raw)
                        for s in p["slots"]:
                            hd = s["frame_header"]
                            fw, fh, cw, ch = int(hd[2]), int(hd[3]), int(hd[4]), int(hd[5])
                            def_slots[(nm[:-4], int(s["group_id"]), int(s["frame_index"]))] = (fw, fh, cw, ch)
                            if nm[:-4] not in def_canvas and fw > 0 and fh > 0:
                                def_canvas[nm[:-4]] = (fw, fh)
                    except Exception:
                        pass
    return pcx_dims, def_canvas, def_slots


def match_official(fpath: Path, pcx_dims, def_canvas, def_slots):
    stem = fpath.stem
    parent = fpath.parent.name.upper()
    m = RE_GF.match(stem)
    if m:
        g, f = int(m.group(1)), int(m.group(2))
        if (parent, g, f) in def_slots:
            return ("def", parent, *def_slots[(parent, g, f)])
        if parent in def_canvas:
            fw, fh = def_canvas[parent]
            return ("def", parent, fw, fh, fw, fh)
    for rx in (RE_DEF_EXACT, RE_DEF_GF, RE_DEF_US):
        m = rx.match(stem)
        if m:
            st, g, f = m.group(1).upper(), int(m.group(2)), int(m.group(3))
            if (st, g, f) in def_slots:
                return ("def", st, *def_slots[(st, g, f)])
    u = stem.upper()
    if u in pcx_dims:
        w, h = pcx_dims[u]
        return ("pcx", u, w, h, w, h)
    if u in def_canvas:
        w, h = def_canvas[u]
        return ("def", u, w, h, w, h)
    tok = u.split("_", 1)[0].split("-", 1)[0]
    if tok in pcx_dims:
        w, h = pcx_dims[tok]
        return ("pcx", tok, w, h, w, h)
    return None


def read_png_wh(p: Path):
    try:
        with p.open("rb") as f:
            hdr = f.read(24)
        if len(hdr) == 24 and hdr[:8] == b"\x89PNG\r\n\x1a\n" and hdr[12:16] == b"IHDR":
            return struct.unpack(">II", hdr[16:24])
    except Exception:
        pass
    return None


def pick_target_n(base_w: int, base_h: int, cur_w: int, cur_h: int) -> int | None:
    max_1x = max(base_w, base_h)
    if max_1x <= 96:
        ladder = (12, 9, 6, 3)
    elif max_1x <= 128:
        ladder = (9, 6, 3)
    elif max_1x <= 384:
        ladder = (6, 3)
    else:
        ladder = (3,)
    scale = min(cur_w / base_w, cur_h / base_h)
    for n in ladder:
        # Allow tiny 1.5% rounding tolerance so e.g. 2.98x isn't falsely rejected
        if scale >= n - 0.02:
            return n
    return None


def premul_lanczos_resize(im: Image.Image, tw: int, th: int) -> Image.Image:
    if im.mode != "RGBA":
        im = im.convert("RGBA")
    arr = np.asarray(im, dtype=np.float32)
    alpha = arr[:, :, 3:4] / 255.0
    rgb_pre = arr[:, :, :3] * alpha
    pre_u8 = np.empty_like(arr, dtype=np.uint8)
    pre_u8[:, :, :3] = np.clip(np.rint(rgb_pre), 0, 255).astype(np.uint8)
    pre_u8[:, :, 3] = arr[:, :, 3].astype(np.uint8)
    resized = Image.fromarray(pre_u8, mode="RGBA").resize((tw, th), Image.Resampling.LANCZOS)
    out = np.asarray(resized, dtype=np.float32)
    a_out = out[:, :, 3:4]
    mask = a_out > 0.5
    rgb_unpre = np.zeros_like(out[:, :, :3])
    np.divide(out[:, :, :3] * 255.0, a_out, out=rgb_unpre, where=mask)
    res_u8 = np.empty((th, tw, 4), dtype=np.uint8)
    res_u8[:, :, :3] = np.clip(np.rint(rgb_unpre), 0, 255).astype(np.uint8)
    res_u8[:, :, 3] = np.clip(np.rint(out[:, :, 3]), 0, 255).astype(np.uint8)
    res_u8[res_u8[:, :, 3] == 0, :3] = 0
    return Image.fromarray(res_u8, mode="RGBA")


def has_transparent_border(im: Image.Image) -> bool:
    if 'A' not in im.getbands() and not (im.mode == 'P' and 'transparency' in im.info):
        return False
    rgba = im if im.mode == 'RGBA' else im.convert('RGBA')
    alpha = np.asarray(rgba.getchannel('A'))
    if alpha.size == 0:
        return False
    return bool(
        (alpha[0, :] < 16).mean() > 0.2
        or (alpha[-1, :] < 16).mean() > 0.2
        or (alpha[:, 0] < 16).mean() > 0.2
        or (alpha[:, -1] < 16).mean() > 0.2
    )


def premul_contain_pad(im: Image.Image, tw: int, th: int) -> Image.Image:
    mw, mh = im.size
    fit_scale = min(tw / mw, th / mh)
    rw = max(1, min(tw, int(round(mw * fit_scale))))
    rh = max(1, min(th, int(round(mh * fit_scale))))
    resized = premul_lanczos_resize(im, rw, rh) if (rw, rh) != (mw, mh) else (im.convert('RGBA') if im.mode != 'RGBA' else im.copy())
    canvas = Image.new('RGBA', (tw, th), (0, 0, 0, 0))
    ox = (tw - rw) // 2
    oy = (th - rh) // 2
    canvas.paste(resized, (ox, oy))
    return canvas


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--masters-root", type=Path, required=True)
    ap.add_argument("--lod-dir", type=Path, default=Path(os.environ.get("H3_LOD_DIR", r"{H3-game}\Data")))
    ap.add_argument("--report-dir", type=Path, required=True)
    ap.add_argument("--workers", type=int, default=max(4, (os.cpu_count() or 8) - 2))
    ap.add_argument("--apply", action="store_true", help="Actually overwrite masters in place")
    ap.add_argument("--pad-transparent-aspect", action="store_true", help="Proportionally scale + transparent-pad transparent-background aspect-mismatch masters")
    args = ap.parse_args()

    t0 = time.perf_counter()
    pcx_dims, def_canvas, def_slots = load_official_dims(args.lod_dir)

    tasks = []
    needs_redraw = []
    stats = {
        "scanned_prod_pngs": 0,
        "unmatched_non_official": 0,
        "already_exact_nx": 0,
        "planned_resize": 0,
        "resized_ok": 0,
        "padded_transparent_ok": 0,
        "opaque_aspect_skipped": 0,
        "resize_errors": 0,
        "needs_redraw_under_3x": 0,
        "needs_redraw_aspect": 0,
        "bytes_before": 0,
        "bytes_after": 0,
    }

    for top in sorted(args.masters_root.iterdir()):
        if not top.is_dir() or top.name not in PROD_TOP:
            continue
        for r, dirs, files in os.walk(top):
            rp = Path(r)
            rel = rp.relative_to(args.masters_root)
            parts = rel.parts
            if len(parts) >= 2 and parts[0] == "\u9b54\u6cd5" and parts[1] == SKIP_MAGIC_SUB:
                dirs[:] = []
                continue
            for fn in files:
                if not fn.lower().endswith(".png"):
                    continue
                fp = rp / fn
                stats["scanned_prod_pngs"] += 1
                wh = read_png_wh(fp)
                if not wh:
                    needs_redraw.append({
                        "category": parts[0], "identity": "", "kind": "unknown",
                        "reason": "CORRUPT_PNG_HEADER", "official_1x": "", "master_px": "",
                        "scale": 0.0, "rel_path": str(rel / fn), "abs_path": str(fp),
                    })
                    continue
                mw, mh = wh
                mo = match_official(fp, pcx_dims, def_canvas, def_slots)
                if not mo:
                    stats["unmatched_non_official"] += 1
                    continue
                kind, ident, fw, fh, cw, ch = mo
                # Choose full canvas vs crop reference
                sx, sy = mw / fw, mh / fh
                aspect_canvas = abs(sx - sy) / max(sx, sy, 1e-6)
                ref_w, ref_h, ref_mode = fw, fh, "canvas"
                if aspect_canvas > 0.05 and cw > 0 and ch > 0 and (cw != fw or ch != fh):
                    csx, csy = mw / cw, mh / ch
                    aspect_crop = abs(csx - csy) / max(csx, csy, 1e-6)
                    if aspect_crop <= 0.05:
                        ref_w, ref_h, ref_mode = cw, ch, "crop"
                        sx, sy, aspect_canvas = csx, csy, aspect_crop

                scale = min(sx, sy)
                if scale < 2.98:
                    stats["needs_redraw_under_3x"] += 1
                    needs_redraw.append({
                        "category": parts[0], "identity": ident, "kind": kind,
                        "reason": "UNDER_3X", "official_1x": f"{ref_w}x{ref_h}({ref_mode})",
                        "master_px": f"{mw}x{mh}", "scale": round(scale, 3),
                        "rel_path": str(rel / fn), "abs_path": str(fp),
                    })
                    continue
                if aspect_canvas > 0.05:
                    if args.pad_transparent_aspect:
                        pad_n = pick_target_n(fw, fh, mw, mh)
                        is_trans = False
                        if pad_n is not None:
                            try:
                                with Image.open(fp) as im_chk:
                                    is_trans = has_transparent_border(im_chk)
                            except Exception:
                                is_trans = False
                        if pad_n is not None and is_trans:
                            tw, th = fw * pad_n, fh * pad_n
                            stats["planned_resize"] += 1
                            tasks.append((fp, tw, th, pad_n, "transparent_pad"))
                            continue
                        stats["opaque_aspect_skipped"] += 1
                    stats["needs_redraw_aspect"] += 1
                    needs_redraw.append({
                        "category": parts[0], "identity": ident, "kind": kind,
                        "reason": f"ASPECT_MISMATCH_OPAQUE_{round(aspect_canvas*100,1)}%" if args.pad_transparent_aspect else f"ASPECT_MISMATCH_{round(aspect_canvas*100,1)}%",
                        "official_1x": f"{fw}x{fh}", "master_px": f"{mw}x{mh}",
                        "scale": round(scale, 3), "rel_path": str(rel / fn), "abs_path": str(fp),
                    })
                    continue

                target_n = pick_target_n(ref_w, ref_h, mw, mh)
                if target_n is None:
                    stats["needs_redraw_under_3x"] += 1
                    needs_redraw.append({
                        "category": parts[0], "identity": ident, "kind": kind,
                        "reason": "UNDER_3X", "official_1x": f"{ref_w}x{ref_h}({ref_mode})",
                        "master_px": f"{mw}x{mh}", "scale": round(scale, 3),
                        "rel_path": str(rel / fn), "abs_path": str(fp),
                    })
                    continue

                tw, th = ref_w * target_n, ref_h * target_n
                if mw == tw and mh == th:
                    stats["already_exact_nx"] += 1
                    continue
                # If already an exact 3x-divisible integer multiple <= target_n, keep as-is
                if mw % ref_w == 0 and mh % ref_h == 0 and (mw // ref_w) == (mh // ref_h):
                    cur_n = mw // ref_w
                    if cur_n in (3, 6, 9, 12) and cur_n <= target_n:
                        stats["already_exact_nx"] += 1
                        continue
                stats["planned_resize"] += 1
                tasks.append((fp, tw, th, target_n, ref_mode))

    def _do_one(item):
        fp, tw, th, target_n, ref_mode = item
        try:
            old_sz = fp.stat().st_size
            with Image.open(fp) as im:
                im.load()
                out_im = premul_contain_pad(im, tw, th) if ref_mode == "transparent_pad" else premul_lanczos_resize(im, tw, th)
            tmp = fp.with_suffix(".png.nxtmp")
            out_im.save(tmp, format="PNG", optimize=True, compress_level=6)
            new_sz = tmp.stat().st_size
            chk = read_png_wh(tmp)
            if chk != (tw, th):
                tmp.unlink(missing_ok=True)
                return (False, old_sz, old_sz, str(fp))
            os.replace(tmp, fp)
            return (True, old_sz, new_sz, ref_mode)
        except Exception as exc:
            return (False, 0, 0, f"{fp}: {exc}")

    errors = []
    if args.apply and tasks:
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            for ok, b0, b1, msg in pool.map(_do_one, tasks):
                stats["bytes_before"] += b0
                stats["bytes_after"] += b1
                if ok:
                    stats["resized_ok"] += 1
                    if msg == "transparent_pad":
                        stats["padded_transparent_ok"] += 1
                else:
                    stats["resize_errors"] += 1
                    errors.append(msg)

    args.report_dir.mkdir(parents=True, exist_ok=True)
    csv_path = args.report_dir / "needs_gpt_redraw_20261201.csv"
    with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["category", "identity", "kind", "reason", "official_1x", "master_px", "scale", "rel_path", "abs_path"])
        for row in needs_redraw:
            w.writerow([row[k] for k in ("category", "identity", "kind", "reason", "official_1x", "master_px", "scale", "rel_path", "abs_path")])
    (args.report_dir / "needs_gpt_redraw_20261201.json").write_text(
        json.dumps({"count": len(needs_redraw), "items": needs_redraw}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    summary = {
        "mode": "apply" if args.apply else "dry_run",
        "elapsed_s": round(time.perf_counter() - t0, 2),
        "stats": stats,
        "needs_redraw_total": len(needs_redraw),
        "needs_redraw_csv": str(csv_path),
        "errors_sample": errors[:20],
    }
    (args.report_dir / "nx_normalize_summary_20261201.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if stats["resize_errors"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
