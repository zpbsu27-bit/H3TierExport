#!/usr/bin/env python3
"""One-step H3 3X asset pipeline:
1. Unpacks baseline Assets3x.pak into isolated staging dir (preserves 100% existing assets).
2. Re-exports qualified N*x normalized masters (excluding 生物, 魔法/动态魔法及特效,
   前期数据, 抓图生图工具, and any asset in needs_gpt_redraw) to exact 3X using
   premultiplied-alpha Lanczos3.
3. Runs L1 visible_pixel_sha256 exact frame deduplication on Sprites3x/*.json.
4. Runs automatic static-base + dynamic-patch (layers + 3x-aligned crop_3x) split
   on flattened multi-frame animations (>=4 frames, >=55% static visible pixels).
5. Encodes 3X PNG payloads to H3BC7Z02 (BC7 Mode 6 + Zstd-19) via h3_bc7_encoder.dll
   for 4x VRAM reduction + fast zero-filter GPU upload.
6. Packs and verifies new Assets3x.pak via H3HD/tools/build_assets3x_pack.py.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import time
import zlib

import numpy as np
from PIL import Image

H3_TOOLS = Path(os.environ.get("H3_TOOLS_DIR", r"{VX-root}\H3\H3HD\tools"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from normalize_masters_nx import (
    PROD_TOP, SKIP_MAGIC_SUB, load_official_dims, match_official,
    premul_lanczos_resize, read_png_wh,
)


def _pakmod():
    """Lazily import build_assets3x_pack only when packing/unpacking PAK archives."""
    if str(H3_TOOLS) not in sys.path:
        sys.path.insert(0, str(H3_TOOLS))
    import build_assets3x_pack as pakmod
    return pakmod


if Path(r"C:\msys64\ucrt64\bin").is_dir():
    os.add_dll_directory(r"C:\msys64\ucrt64\bin")
BC7_DLL = ctypes.CDLL(str(Path(os.environ.get("H3_BC7_DLL", Path(__file__).resolve().parent.parent / "build" / "h3_bc7_encoder.dll"))))
BC7_DLL.h3_encode_rgba_to_bc7z01.argtypes = [
    ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32,
    ctypes.c_char_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
]
BC7_DLL.h3_encode_rgba_to_bc7z01.restype = ctypes.c_int
BC7_DLL.h3_encode_rgba_to_bc7z02.argtypes = [
    ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32,
    ctypes.c_char_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32), ctypes.c_int,
]
BC7_DLL.h3_encode_rgba_to_bc7z02.restype = ctypes.c_int
BC7_DLL.h3_zstd_compress.argtypes = [
    ctypes.c_char_p, ctypes.c_uint32,
    ctypes.c_char_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32), ctypes.c_int,
]
BC7_DLL.h3_zstd_compress.restype = ctypes.c_int
BC7_DLL.h3_zstd_decompress.argtypes = [
    ctypes.c_char_p, ctypes.c_uint32,
    ctypes.c_char_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
]
BC7_DLL.h3_zstd_decompress.restype = ctypes.c_int


def _zstd_compress_blocks(raw_blocks: bytes, level: int = 19) -> bytes:
    cap = len(raw_blocks) + max(4096, len(raw_blocks) // 16)
    buf = ctypes.create_string_buffer(cap)
    out_len = ctypes.c_uint32(0)
    rc = BC7_DLL.h3_zstd_compress(raw_blocks, len(raw_blocks), buf, cap, ctypes.byref(out_len), level)
    if rc == -3 and out_len.value > cap:
        cap = out_len.value + 1024
        buf = ctypes.create_string_buffer(cap)
        rc = BC7_DLL.h3_zstd_compress(raw_blocks, len(raw_blocks), buf, cap, ctypes.byref(out_len), level)
    if rc != 0:
        raise RuntimeError(f"h3_zstd_compress failed rc={rc}")
    return buf.raw[:out_len.value]


def _zstd_decompress_blocks(comp: bytes, expected_len: int) -> bytes:
    buf = ctypes.create_string_buffer(expected_len)
    out_len = ctypes.c_uint32(0)
    rc = BC7_DLL.h3_zstd_decompress(comp, len(comp), buf, expected_len, ctypes.byref(out_len))
    if rc != 0 or out_len.value != expected_len:
        raise RuntimeError(f"h3_zstd_decompress failed rc={rc} got={out_len.value} exp={expected_len}")
    return buf.raw[:expected_len]


def _decompress_h3bc7_blocks(blob: bytes) -> tuple[bytes, int, int, int, int]:
    magic = blob[:8]
    _, w, h, aw, ah = struct.unpack_from("<8s4I", blob, 0)
    exp = (aw // 4) * (ah // 4) * 16
    if magic == b"H3BC7Z02":
        return _zstd_decompress_blocks(blob[24:], exp), w, h, aw, ah
    if magic == b"H3BC7Z01":
        return zlib.decompress(blob[24:]), w, h, aw, ah
    raise ValueError(f"Unknown H3BC7 magic: {magic!r}")

_BC7_W4 = np.array([0, 4, 9, 13, 17, 21, 26, 30, 34, 38, 43, 47, 51, 55, 60, 64], dtype=np.uint16)


def clean_zero_alpha_4x4_rgba(arr_rgba: np.ndarray) -> np.ndarray:
    """Zero RGB in any 4x4 BC7 block whose 16 pixels all have alpha == 0."""
    h, w, c = arr_rgba.shape
    assert c == 4
    if arr_rgba[:, :, 3].min() > 0:
        return np.ascontiguousarray(arr_rgba, dtype=np.uint8)
    clean = np.ascontiguousarray(arr_rgba, dtype=np.uint8).copy()
    bh4, bw4 = h // 4, w // 4
    if bh4 > 0 and bw4 > 0:
        ab = clean[: bh4 * 4, : bw4 * 4, 3].reshape(bh4, 4, bw4, 4).max(axis=(1, 3))
        zblk = ab == 0
        if zblk.any():
            zpx = np.repeat(np.repeat(zblk, 4, axis=0), 4, axis=1)
            clean[: bh4 * 4, : bw4 * 4][zpx] = 0
    return clean


def recompress_bc7z01_lvl9(blob: bytes) -> bytes:
    """Losslessly canonicalize empty 4x4 alpha blocks and recompress H3BC7Z01/Z02 to H3BC7Z02 (Zstd level 19)."""
    if blob[:8] not in (b"H3BC7Z01", b"H3BC7Z02") or len(blob) <= 24:
        return blob
    dec, _, _, _, _ = _decompress_h3bc7_blocks(blob)
    u64 = np.frombuffer(dec, dtype="<u8").reshape(-1, 2)
    a0 = (u64[:, 0] >> 49) & 0x7F
    a1 = (u64[:, 0] >> 56) & 0x7F
    p0 = (u64[:, 0] >> 63) & 1
    p1 = u64[:, 1] & 1
    zero_a = ((a0 | p0) == 0) & ((a1 | p1) == 0)
    if zero_a.any():
        u64_mut = u64.copy()
        u64_mut[zero_a, 0] = 0x40
        u64_mut[zero_a, 1] = 0
        dec = u64_mut.tobytes()
    z19 = _zstd_compress_blocks(dec, 19)
    cand = b"H3BC7Z02" + blob[8:24] + z19
    return cand if (blob[:8] == b"H3BC7Z01" or len(cand) < len(blob)) else blob


def decode_h3bc7z01_rgba(blob: bytes) -> np.ndarray:
    """Decode H3BC7Z01/H3BC7Z02 (Mode 6 BC7 + zlib/Zstd) blob back into (H, W, 4) uint8 RGBA."""
    if blob[:8] not in (b"H3BC7Z01", b"H3BC7Z02"):
        raise ValueError("Not an H3BC7Z01/Z02 payload")
    raw, w, h, aw, ah = _decompress_h3bc7_blocks(blob)
    bw, bh = aw // 4, ah // 4
    u64 = np.frombuffer(raw, dtype="<u8").reshape(bw * bh, 2)
    lo, hi = u64[:, 0], u64[:, 1]
    r0 = (lo >> 7) & 0x7F
    r1 = (lo >> 14) & 0x7F
    g0 = (lo >> 21) & 0x7F
    g1 = (lo >> 28) & 0x7F
    b0 = (lo >> 35) & 0x7F
    b1 = (lo >> 42) & 0x7F
    a0 = (lo >> 49) & 0x7F
    a1 = (lo >> 56) & 0x7F
    p0 = (lo >> 63) & 1
    p1 = hi & 1
    ep0 = np.stack([(r0 << 1) | p0, (g0 << 1) | p0, (b0 << 1) | p0, (a0 << 1) | p0], axis=1).astype(np.uint16)
    ep1 = np.stack([(r1 << 1) | p1, (g1 << 1) | p1, (b1 << 1) | p1, (a1 << 1) | p1], axis=1).astype(np.uint16)
    idxs = np.empty((bw * bh, 16), dtype=np.uint8)
    idxs[:, 0] = (hi >> 1) & 0x7
    for i in range(1, 16):
        idxs[:, i] = (hi >> (4 * i)) & 0xF
    wt = _BC7_W4[idxs]
    pix = ((ep0[:, None, :] * (64 - wt[:, :, None]) + ep1[:, None, :] * wt[:, :, None] + 32) >> 6).astype(np.uint8)
    return pix.reshape(bh, bw, 4, 4, 4).transpose(0, 2, 1, 3, 4).reshape(ah, aw, 4)[:h, :w]


def encode_rgba_bc7z01(arr_rgba: np.ndarray) -> bytes:
    """Encode RGBA array to H3BC7Z02 with 4x4 zero-alpha cleanup and Zstd level 19."""
    clean = clean_zero_alpha_4x4_rgba(arr_rgba)
    h, w, _ = clean.shape
    raw = clean.tobytes()
    aw = (w + 3) & ~3
    ah = (h + 3) & ~3
    raw_bc7_len = (aw // 4) * (ah // 4) * 16
    cap = 24 + len(zlib.compress(b"\x00" * min(raw_bc7_len, 16))) + raw_bc7_len + 4096
    buf = ctypes.create_string_buffer(cap)
    out_len = ctypes.c_uint32(0)
    rc = BC7_DLL.h3_encode_rgba_to_bc7z02(raw, w, h, buf, cap, ctypes.byref(out_len), 19)
    if rc == -3 and out_len.value > cap:
        cap = out_len.value + 1024
        buf = ctypes.create_string_buffer(cap)
        rc = BC7_DLL.h3_encode_rgba_to_bc7z02(raw, w, h, buf, cap, ctypes.byref(out_len), 19)
    if rc != 0:
        raise RuntimeError(f"BC7 encode failed rc={rc} for {w}x{h}")
    return recompress_bc7z01_lvl9(buf.raw[:out_len.value])


def unpack_baseline_pak(pak_path: Path, staging: Path) -> dict:
    t0 = time.perf_counter()
    pakmod = _pakmod()
    staging.mkdir(parents=True, exist_ok=True)
    with pak_path.open("rb") as rf:
        idx = pakmod._read_pack_index(rf)
        salt, key = idx["salt"], idx["key"]
        blob_cache: dict[int, bytes] = {}
        asset_cnt = 0
        for _, _, poff, psize, blob_idx, _, rel_upper in pakmod._iter_pack_assets(idx):
            data = blob_cache.get(blob_idx)
            if data is None:
                rf.seek(poff)
                enc = rf.read(psize)
                data = pakmod.chacha20_xor(key, pakmod.make_asset_nonce_v2(salt, blob_idx, psize), enc)
                # Only cache if small enough or keep directly
                if len(blob_cache) < 2000:
                    blob_cache[blob_idx] = data
            dst = staging / Path(*rel_upper.split("/"))
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(data)
            asset_cnt += 1
        json_cnt = 0
        for _, _, _, _, _, stem, raw_json in pakmod._iter_pack_jsons(idx):
            dst = staging / "SPRITES3X" / f"{stem}.json"
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(raw_json)
            json_cnt += 1
    return {"unpacked_assets": asset_cnt, "unpacked_jsons": json_cnt, "elapsed_s": round(time.perf_counter() - t0, 2)}


def visible_sha256(arr: np.ndarray) -> str:
    v = arr.copy()
    v[v[:, :, 3] == 0, :3] = 0
    return hashlib.sha256(v.tobytes()).hexdigest()


def reexport_masters_into_staging(masters_root: Path, lod_dir: Path, staging: Path,
                                  redraw_set: set[str], workers: int) -> dict:
    t0 = time.perf_counter()
    pcx_dims, def_canvas, def_slots = load_official_dims(lod_dir)

    # Index existing staging assets (case-insensitive map)
    staging_data3x = {p.name.upper(): p for p in (staging / "DATA3X").glob("*.png")} if (staging / "DATA3X").is_dir() else {}
    staging_sprites_json = {p.stem.upper(): p for p in (staging / "SPRITES3X").glob("*.json")} if (staging / "SPRITES3X").is_dir() else {}

    # Collect qualified master files
    jobs = []  # (master_path, target_path, target_w, target_h)
    skipped_redraw = 0
    skipped_unmapped = 0

    for top in sorted(masters_root.iterdir()):
        if not top.is_dir() or top.name not in PROD_TOP:
            continue
        for r, dirs, files in os.walk(top):
            rp = Path(r)
            rel = rp.relative_to(masters_root)
            parts = rel.parts
            if len(parts) >= 2 and parts[0] == "\u9b54\u6cd5" and parts[1] == SKIP_MAGIC_SUB:
                dirs[:] = []
                continue
            for fn in files:
                if not fn.lower().endswith(".png"):
                    continue
                fp = rp / fn
                if str(fp) in redraw_set:
                    skipped_redraw += 1
                    continue
                wh = read_png_wh(fp)
                if not wh:
                    continue
                mw, mh = wh
                mo = match_official(fp, pcx_dims, def_canvas, def_slots)
                if not mo:
                    skipped_unmapped += 1
                    continue
                kind, ident, fw, fh, cw, ch = mo
                # Only re-export if master is exact integer multiple of full canvas (>=3x)
                if mw % fw == 0 and mh % fh == 0 and (mw // fw) == (mh // fh) and (mw // fw) >= 3:
                    tw, th = fw * 3, fh * 3
                    if kind == "pcx":
                        key = f"{ident}.PNG"
                        if key in staging_data3x:
                            jobs.append((fp, staging_data3x[key], tw, th))
                    elif kind == "def":
                        # Check if staging has matching descriptor and single-file slot
                        m_gf = re.match(r"^(\d+)_(\d+)$", fp.stem)
                        if m_gf and ident in staging_sprites_json:
                            g, f = int(m_gf.group(1)), int(m_gf.group(2))
                            cand = staging / "SPRITES3X" / ident / f"{g}_{f}.png"
                            if cand.is_file():
                                jobs.append((fp, cand, tw, th))

    # Deduplicate by target_path (keep last/most recent mtime)
    by_target = {}
    for mp, tp, tw, th in jobs:
        prev = by_target.get(tp)
        if prev is None or mp.stat().st_mtime >= prev[0].stat().st_mtime:
            by_target[tp] = (mp, tp, tw, th)

    def _run_one(item):
        mp, tp, tw, th = item
        with Image.open(mp) as im:
            im.load()
            if im.size == (tw, th) and im.mode == "RGBA":
                out_im = im.copy()
            else:
                out_im = premul_lanczos_resize(im, tw, th)
        out_im.save(tp, format="PNG", compress_level=1)
        return 1

    updated = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for c in pool.map(_run_one, by_target.values()):
            updated += c
    return {
        "reexported_3x_files": updated,
        "skipped_redraw": skipped_redraw,
        "elapsed_s": round(time.perf_counter() - t0, 2),
    }


def _read_staging_rgba(fp: Path) -> tuple[np.ndarray, bool]:
    """Load RGBA from either a standard PNG or an H3BC7Z01/H3BC7Z02 payload."""
    raw = fp.read_bytes()
    if raw[:8] in (b"H3BC7Z01", b"H3BC7Z02"):
        return decode_h3bc7z01_rgba(raw), True
    with Image.open(fp) as im:
        im.load()
        return np.asarray(im.convert("RGBA"), dtype=np.uint8), False


def _write_staging_rgba(fp: Path, arr: np.ndarray, as_bc7: bool, bc7_cache: dict[str, bytes] | None = None) -> int:
    """Write RGBA as compressed H3BC7Z02 or fast PNG, returning written byte count."""
    clean = clean_zero_alpha_4x4_rgba(arr)
    if as_bc7:
        key = f"{visible_sha256(clean)}_{clean.shape[1]}x{clean.shape[0]}"
        blob = bc7_cache.get(key) if bc7_cache is not None else None
        if blob is None:
            blob = encode_rgba_bc7z01(clean)
            if bc7_cache is not None:
                bc7_cache[key] = blob
        fp.write_bytes(blob)
        return len(blob)
    Image.fromarray(clean, mode="RGBA").save(fp, format="PNG", compress_level=1)
    return fp.stat().st_size


def _align12_bbox(mask_bh_bw: np.ndarray, h: int, w: int) -> tuple[int, int, int, int] | None:
    """Compute a 12x12-aligned (divisible by both 3x and 4x4 BC7) bounding box."""
    ys, xs = np.nonzero(mask_bh_bw)
    if len(xs) == 0:
        return None
    x0 = int(xs.min()) * 12
    y0 = int(ys.min()) * 12
    x1 = min(w, (int(xs.max()) + 1) * 12)
    y1 = min(h, (int(ys.max()) + 1) * 12)
    cw = min(w - x0, ((x1 - x0 + 2) // 3) * 3)
    ch = min(h - y0, ((y1 - y0 + 2) // 3) * 3)
    return (x0, y0, cw, ch) if (cw > 0 and ch > 0) else None


def _reconstruct_sprite_frames(folder: Path, images: list[dict]) -> tuple[list[np.ndarray], bool, int, bool, list[bytes | None]] | None:
    """Reconstruct RGBA frames for simple/layered descriptors; also keep raw H3BC7Z01/Z02 blobs when unlayered."""
    file_map = {p.name.upper(): p for p in folder.iterdir() if p.is_file()}
    cache: dict[str, tuple[np.ndarray, bytes | None]] = {}
    used_bc7 = False
    has_layers = False
    ref_bc7_bytes = 0
    frames: list[np.ndarray] = []
    frame_blobs: list[bytes | None] = []

    def _get(fn: str) -> tuple[np.ndarray, bytes | None]:
        nonlocal used_bc7, ref_bc7_bytes
        key = fn.upper()
        if key not in cache:
            fp = file_map.get(key)
            if fp is None:
                raise FileNotFoundError(fn)
            raw = fp.read_bytes()
            if raw[:8] in (b"H3BC7Z01", b"H3BC7Z02"):
                arr = decode_h3bc7z01_rgba(raw)
                used_bc7 = True
                ref_bc7_bytes += len(raw)
                cache[key] = (arr, raw)
            else:
                with Image.open(fp) as im:
                    im.load()
                    arr = np.asarray(im.convert("RGBA"), dtype=np.uint8)
                ref_bc7_bytes += len(encode_rgba_bc7z01(arr))
                cache[key] = (arr, None)
        return cache[key]

    try:
        for it in images:
            if not isinstance(it, dict) or "rect_3x" in it or "atlas_page" in it or "crop_3x" in it:
                return None
            if "layers" in it:
                has_layers = True
                lays = []
                for l in it["layers"]:
                    arr, _ = _get(l["file"])
                    if "crop_3x" in l:
                        cw, ch = l["canvas_3x"]
                        x0, y0, w0, h0 = l["crop_3x"]
                        full = np.zeros((ch, cw, 4), dtype=np.uint8)
                        full[y0 : y0 + h0, x0 : x0 + w0] = arr
                        lays.append(full)
                    else:
                        lays.append(arr)
                comp = lays[0].copy()
                for ov in lays[1:]:
                    comp = _alpha_over(comp, ov, (0, 0, comp.shape[1], comp.shape[0]))
                frames.append(comp)
                frame_blobs.append(None)
            elif "file" in it:
                arr, blob = _get(it["file"])
                frames.append(arr)
                frame_blobs.append(blob)
            else:
                return None
    except Exception:
        return None
    return frames, used_bc7, ref_bc7_bytes, has_layers, frame_blobs


def _visible_max_diff(a: np.ndarray, b: np.ndarray) -> int:
    """Compute max channel error over alpha and visible (alpha > 0) pixels only."""
    ad = int(np.max(np.abs(a[:, :, 3].astype(np.int16) - b[:, :, 3].astype(np.int16))))
    vis = (a[:, :, 3] > 0) | (b[:, :, 3] > 0)
    if not vis.any():
        return ad
    rd = int(np.max(np.abs(a[:, :, :3].astype(np.int16) - b[:, :, :3].astype(np.int16))[vis]))
    return max(ad, rd)


def _slice_bc7z01_masked(src_blob: bytes, keep_mask_12: np.ndarray, box: tuple[int, int, int, int] | None = None) -> bytes:
    """Slice exact 4x4 BC7 Mode 6 blocks on a 12x12 mask without re-quantizing pixels."""
    raw_blk, w, h, aw, ah = _decompress_h3bc7_blocks(src_blob)
    blocks = np.frombuffer(raw_blk, dtype=np.uint8).reshape(ah // 4, aw // 4, 16)
    keep_4x4 = np.repeat(np.repeat(keep_mask_12, 3, axis=0), 3, axis=1)[: ah // 4, : aw // 4]
    if box is None:
        out_w, out_h = w, h
        sub_blk = blocks.copy()
        sub_keep = keep_4x4
    else:
        x0, y0, cw, ch = box
        assert (x0 % 4 == 0) and (y0 % 4 == 0)
        bx0, by0 = x0 // 4, y0 // 4
        out_w, out_h = cw, ch
        baw = (out_w + 3) & ~3
        bah = (out_h + 3) & ~3
        bw4, bh4 = baw // 4, bah // 4
        sub_blk = blocks[by0 : by0 + bh4, bx0 : bx0 + bw4].copy()
        sub_keep = keep_4x4[by0 : by0 + bh4, bx0 : bx0 + bw4]
    if (~sub_keep).any():
        canon_zero = np.array([0x40] + [0] * 15, dtype=np.uint8)
        sub_blk[~sub_keep] = canon_zero
    naw = (out_w + 3) & ~3
    nah = (out_h + 3) & ~3
    hdr = struct.pack("<8s4I", b"H3BC7Z02", out_w, out_h, naw, nah)
    return hdr + _zstd_compress_blocks(sub_blk.tobytes(), 19)


def _alpha_over(base_arr: np.ndarray, patch: np.ndarray, box: tuple[int, int, int, int]) -> np.ndarray:
    """Porter-Duff straight-alpha composite of patch over base_arr for exact reconstruction."""
    x0, y0, cw, ch = box
    out = base_arr.copy()
    dst = out[y0 : y0 + ch, x0 : x0 + cw]
    sa = patch[:, :, 3:4].astype(np.float32) / 255.0
    da = dst[:, :, 3:4].astype(np.float32) / 255.0
    oa = sa + da * (1.0 - sa)
    nz = oa[:, :, 0] > 1e-6
    rgb_num = patch[:, :, :3].astype(np.float32) * sa + dst[:, :, :3].astype(np.float32) * (da * (1.0 - sa))
    res_rgb = np.zeros_like(dst[:, :, :3], dtype=np.float32)
    res_rgb[nz] = rgb_num[nz] / oa[nz]
    dst[:, :, :3] = np.clip(np.round(res_rgb), 0, 255).astype(np.uint8)
    dst[:, :, 3] = np.clip(np.round(oa[:, :, 0] * 255.0), 0, 255).astype(np.uint8)
    return out


def _evaluate_block_strategy(
    base_arr: np.ndarray,
    u_frames: list[np.ndarray],
    blk_masks: list[np.ndarray],
    bc7_bytes_fn,
    diff_thresh: int,
    base_keep_12: np.ndarray | None = None,
    src_blobs: list[bytes | None] | None = None,
) -> tuple[int, bytes | None, dict[str, tuple[str, np.ndarray, bytes | None]], dict[int, tuple[str, tuple[int, int, int, int]] | None]] | None:
    """Pack per-frame 12x12 patches onto base_arr and reject if any visible error exceeds diff_thresh."""
    h, w, _ = base_arr.shape
    use_raw_bc7 = src_blobs is not None and base_keep_12 is not None and src_blobs[0] is not None
    base_blob = _slice_bc7z01_masked(src_blobs[0], base_keep_12, None) if use_raw_bc7 else None
    total_sz = len(base_blob) if base_blob is not None else len(bc7_bytes_fn(base_arr))
    patch_blobs: dict[str, tuple[str, np.ndarray, bytes | None]] = {}
    uid_patch_spec: dict[int, tuple[str, tuple[int, int, int, int]] | None] = {}

    for uid, f_arr in enumerate(u_frames):
        f_blk = blk_masks[uid]
        if not f_blk.any():
            uid_patch_spec[uid] = None
            rec = base_arr
        else:
            box = _align12_bbox(f_blk, h, w)
            if box is None:
                return None
            x0, y0, cw, ch = box
            f_blk_px = np.repeat(np.repeat(f_blk, 12, axis=0), 12, axis=1)[:h, :w]
            patch = f_arr[y0 : y0 + ch, x0 : x0 + cw].copy()
            patch[~f_blk_px[y0 : y0 + ch, x0 : x0 + cw]] = 0
            pkey = f"{visible_sha256(patch)}_{cw}x{ch}"
            if pkey not in patch_blobs:
                p_name = f"_dyn_{len(patch_blobs):03d}_{pkey[:8]}.png"
                s_blob = src_blobs[uid] if src_blobs is not None else None
                p_blob = _slice_bc7z01_masked(s_blob, f_blk, box) if (use_raw_bc7 and s_blob is not None) else None
                patch_blobs[pkey] = (p_name, patch, p_blob)
                total_sz += len(p_blob) if p_blob is not None else len(bc7_bytes_fn(patch))
            uid_patch_spec[uid] = (patch_blobs[pkey][0], box)
            rec = _alpha_over(base_arr, patch, box)
        if _visible_max_diff(rec, f_arr) > diff_thresh:
            return None

    return total_sz, base_blob, patch_blobs, uid_patch_spec


def _plan_12x12_split(u_frames: list[np.ndarray], budget_bytes: int, bc7_bytes_fn, diff_thresh: int, src_blobs: list[bytes | None] | None = None):
    """Find the smallest verified 12x12 2-layer split strictly below budget_bytes, or None."""
    shapes = {(arr.shape[0], arr.shape[1]) for arr in u_frames}
    if len(shapes) != 1 or len(u_frames) < 3:
        return None
    h, w = next(iter(shapes))
    if w < 96 or h < 96 or (w % 3 != 0) or (h % 3 != 0):
        return None

    stk = np.stack(u_frames, axis=0)
    stk_vis = stk.copy()
    stk_vis[stk_vis[:, :, :, 3] == 0, :3] = 0
    f0_i = stk_vis[0].astype(np.int16)
    diff_u = np.max(np.abs(stk_vis.astype(np.int16) - f0_i[None]), axis=(0, 3))
    bh12, bw12 = (h + 11) // 12, (w + 11) // 12
    dp = np.zeros((bh12 * 12, bw12 * 12), dtype=np.int16)
    dp[:h, :w] = diff_u
    blk_u = dp.reshape(bh12, 12, bw12, 12).max(axis=(1, 3)) > diff_thresh

    fg_any = (stk[:, :, :, 3] > 0).any(axis=0)
    fp = np.zeros((bh12 * 12, bw12 * 12), dtype=bool)
    fp[:h, :w] = fg_any
    blk_fg = fp.reshape(bh12, 12, bw12, 12).any(axis=(1, 3))
    act_u = blk_u & blk_fg

    best = None
    best_bytes = budget_bytes

    # Candidate A: union12 (12x12 holes on _static_base, per-frame act_u & fg_k patches)
    if 0 < int(act_u.sum()) <= int(0.78 * max(1, int(blk_fg.sum()))):
        base_arr = stk[0].copy()
        act_px = np.repeat(np.repeat(act_u, 12, axis=0), 12, axis=1)[:h, :w]
        base_arr[act_px] = 0
        blk_masks = []
        for f_arr in u_frames:
            fa = np.zeros((bh12 * 12, bw12 * 12), dtype=bool)
            fa[:h, :w] = f_arr[:, :, 3] > 0
            blk_masks.append(act_u & fa.reshape(bh12, 12, bw12, 12).any(axis=(1, 3)))
        res = _evaluate_block_strategy(base_arr, u_frames, blk_masks, bc7_bytes_fn, diff_thresh, ~act_u, src_blobs)
        if res is not None and res[0] < best_bytes:
            best_bytes = res[0]
            best = (base_arr, res[1], res[2], res[3], (w, h))

    # Candidate B: opaque_f0_12 (Frame 0 untouched base + opaque changed 12x12 patches)
    if (stk[0, :, :, 3] >= 250).mean() > 0.70:
        blk_masks = [np.zeros((bh12, bw12), dtype=bool)]
        valid_op = True
        for f_arr in u_frames[1:]:
            fv = f_arr.copy()
            fv[fv[:, :, 3] == 0, :3] = 0
            df = np.max(np.abs(fv.astype(np.int16) - f0_i), axis=2)
            dpf = np.zeros((bh12 * 12, bw12 * 12), dtype=np.int16)
            dpf[:h, :w] = df
            f_blk = dpf.reshape(bh12, 12, bw12, 12).max(axis=(1, 3)) > diff_thresh
            if f_blk.any():
                f_blk_px = np.repeat(np.repeat(f_blk, 12, axis=0), 12, axis=1)[:h, :w]
                if (f_blk_px & (stk[0, :, :, 3] > 0) & (f_arr[:, :, 3] < 252)).any():
                    valid_op = False
                    break
            blk_masks.append(f_blk)
        if valid_op:
            res = _evaluate_block_strategy(stk[0], u_frames, blk_masks, bc7_bytes_fn, diff_thresh, np.ones((bh12, bw12), dtype=bool), src_blobs)
            if res is not None and res[0] < best_bytes:
                best_bytes = res[0]
                best = (stk[0], res[1], res[2], res[3], (w, h))

    return best


def optimize_sprites3x_frames(staging: Path, diff_thresh: int = 4) -> dict:
    """L1 visible-pixel dedup + 12x12 BC7-safe static-base/dynamic-patch layer split."""
    t0 = time.perf_counter()
    sprites_dir = staging / "SPRITES3X"
    if not sprites_dir.is_dir():
        return {"dedup_frames_removed": 0, "split_defs": 0, "elapsed_s": 0.0}

    dedup_frames_removed = 0
    split_defs = 0
    split_bytes_before = 0
    split_bytes_after = 0

    parsed_docs: list[tuple[Path, dict, Path]] = []
    folder_ref_count: dict[Path, int] = {}
    for jp in sorted(sprites_dir.glob("*.json")):
        try:
            doc = json.loads(jp.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        if not isinstance(doc, dict) or not isinstance(doc.get("images"), list):
            continue
        basepath = str(doc.get("basepath") or "").replace("\\", "/").strip("/")
        if not basepath:
            continue
        folder = sprites_dir / basepath
        if not folder.is_dir():
            continue
        rkey = folder.resolve()
        folder_ref_count[rkey] = folder_ref_count.get(rkey, 0) + 1
        parsed_docs.append((jp, doc, folder))

    bc7_size_cache: dict[str, bytes] = {}

    def _bc7_bytes(arr: np.ndarray) -> bytes:
        clean = clean_zero_alpha_4x4_rgba(arr)
        key = f"{visible_sha256(clean)}_{clean.shape[1]}x{clean.shape[0]}"
        blob = bc7_size_cache.get(key)
        if blob is None:
            blob = encode_rgba_bc7z01(clean)
            bc7_size_cache[key] = blob
        return blob

    for jp, doc, folder in parsed_docs:
        images = doc["images"]
        if len(images) < 2 or folder_ref_count.get(folder.resolve(), 1) > 1:
            continue
        loaded_res = _reconstruct_sprite_frames(folder, images)
        if loaded_res is None:
            continue
        frames, used_bc7, cur_bc7_bytes, has_layers, frame_blobs = loaded_res
        if has_layers and used_bc7:
            # Never re-encode already BC7-compressed misaligned layers (zero 2nd-gen loss)
            continue

        uid_by_sha: dict[str, int] = {}
        u_frames: list[np.ndarray] = []
        u_blobs: list[bytes | None] = []
        frame_to_uid: list[int] = []
        for idx, arr in enumerate(frames):
            sh = visible_sha256(arr)
            uid = uid_by_sha.get(sh)
            if uid is None:
                uid = len(u_frames)
                uid_by_sha[sh] = uid
                u_frames.append(arr)
                u_blobs.append(frame_blobs[idx])
            frame_to_uid.append(uid)

        l1_bc7_bytes = sum(len(b) if b is not None else len(_bc7_bytes(arr)) for arr, b in zip(u_frames, u_blobs))
        plan = _plan_12x12_split(u_frames, min(cur_bc7_bytes, l1_bc7_bytes), _bc7_bytes, diff_thresh, u_blobs)

        if plan is not None:
            before_b = sum(p.stat().st_size for p in folder.iterdir() if p.is_file())
            base_arr, base_blob, patch_blobs, uid_patch_spec, (w, h) = plan
            keep_names = {"_static_base.png"}
            if base_blob is not None:
                (folder / "_static_base.png").write_bytes(base_blob)
            else:
                _write_staging_rgba(folder / "_static_base.png", base_arr, used_bc7, bc7_size_cache)
            for p_name, patch, p_blob in patch_blobs.values():
                keep_names.add(p_name)
                if p_blob is not None:
                    (folder / p_name).write_bytes(p_blob)
                else:
                    _write_staging_rgba(folder / p_name, patch, used_bc7, bc7_size_cache)
            for idx, it in enumerate(images):
                spec = uid_patch_spec[frame_to_uid[idx]]
                it.pop("file", None)
                if spec is None:
                    it["layers"] = [{"file": "_static_base.png"}]
                else:
                    p_name, (x0, y0, cw, ch) = spec
                    it["layers"] = [
                        {"file": "_static_base.png"},
                        {"file": p_name, "canvas_3x": [w, h], "crop_3x": [x0, y0, cw, ch]},
                    ]
            keep_upper = {n.upper() for n in keep_names}
            for p in list(folder.iterdir()):
                if p.is_file() and p.name.upper() not in keep_upper:
                    p.unlink(missing_ok=True)
            after_b = sum(p.stat().st_size for p in folder.iterdir() if p.is_file())
            split_defs += 1
            split_bytes_before += before_b
            split_bytes_after += after_b
            jp.write_text(json.dumps(doc, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
        elif all("layers" not in it and "file" in it for it in images):
            sha_to_canon: dict[str, str] = {}
            used_files: set[str] = set()
            changed_json = False
            for idx, it in enumerate(images):
                fn = it["file"]
                sh = visible_sha256(frames[idx])
                canon = sha_to_canon.get(sh)
                if canon is None:
                    sha_to_canon[sh] = fn
                    used_files.add(fn.upper())
                elif canon != fn:
                    it["file"] = canon
                    changed_json = True
                    dedup_frames_removed += 1
            if changed_json:
                for p in list(folder.iterdir()):
                    if p.is_file() and p.name.upper() not in used_files:
                        p.unlink(missing_ok=True)
                jp.write_text(json.dumps(doc, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")

    return {
        "dedup_frames_removed": dedup_frames_removed,
        "split_defs": split_defs,
        "split_png_mib_before": round(split_bytes_before / 1048576, 2),
        "split_png_mib_after": round(split_bytes_after / 1048576, 2),
        "elapsed_s": round(time.perf_counter() - t0, 2),
    }


def transcode_staging_to_bc7z01(staging: Path, workers: int) -> dict:
    t0 = time.perf_counter()
    png_files = []
    for sub in ("DATA3X", "SPRITES3X", "DEFS", "UI"):
        sd = staging / sub
        if sd.is_dir():
            for p in sd.rglob("*.png"):
                png_files.append(p)

    # Recompress/upgrade existing H3BC7Z01/Z02 losslessly (zero-alpha 4x4 + Zstd-19) or encode PNGs to H3BC7Z02
    def _encode_path(p: Path):
        old_b = p.read_bytes()
        if old_b[:8] in (b"H3BC7Z01", b"H3BC7Z02"):
            new_b = recompress_bc7z01_lvl9(old_b)
            if len(new_b) < len(old_b):
                p.write_bytes(new_b)
                return (len(old_b), len(new_b), 1)
            return (len(old_b), len(old_b), 0)
        with Image.open(p) as im:
            im.load()
            arr = np.asarray(im.convert("RGBA"), dtype=np.uint8)
        bc7_blob = encode_rgba_bc7z01(arr)
        p.write_bytes(bc7_blob)
        return (len(old_b), len(bc7_blob), 1)

    total_before = 0
    total_after = 0
    encoded = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for b0, b1, c in pool.map(_encode_path, png_files):
            total_before += b0
            total_after += b1
            encoded += c
    return {
        "bc7_encoded_files": encoded,
        "raw_png_mib": round(total_before / 1048576, 2),
        "bc7z01_mib": round(total_after / 1048576, 2),
        "elapsed_s": round(time.perf_counter() - t0, 2),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--baseline-pak", type=Path, required=True)
    ap.add_argument("--masters-root", type=Path, required=True)
    ap.add_argument("--redraw-json", type=Path, required=True)
    ap.add_argument("--lod-dir", type=Path, default=Path(os.environ.get("H3_LOD_DIR", r"{H3-game}\Data")))
    ap.add_argument("--staging-dir", type=Path, required=True)
    ap.add_argument("--output-pak", type=Path, required=True)
    ap.add_argument("--workers", type=int, default=max(4, (os.cpu_count() or 8) - 2))
    ap.add_argument("--skip-master-reexport", action="store_true")
    args = ap.parse_args()

    t_all = time.perf_counter()
    redraw_doc = json.loads(args.redraw_json.read_text(encoding="utf-8"))
    redraw_set = {item["abs_path"] for item in redraw_doc.get("items", [])}

    s1 = unpack_baseline_pak(args.baseline_pak, args.staging_dir)
    print("STEP1_UNPACK:", json.dumps(s1))
    s2 = {"skipped": True} if args.skip_master_reexport else reexport_masters_into_staging(args.masters_root, args.lod_dir, args.staging_dir, redraw_set, args.workers)
    print("STEP2_REEXPORT:", json.dumps(s2))
    s3 = optimize_sprites3x_frames(args.staging_dir)
    print("STEP3_OPTIMIZE:", json.dumps(s3))
    s4 = transcode_staging_to_bc7z01(args.staging_dir, args.workers)
    print("STEP4_BC7Z01:", json.dumps(s4))

    pakmod = _pakmod()
    pack_summary = pakmod.build_pack(args.staging_dir, args.output_pak)
    verify_summary = pakmod.verify_pack(args.output_pak)
    result = {
        "step1_unpack": s1,
        "step2_reexport": s2,
        "step3_optimize": s3,
        "step4_bc7z01": s4,
        "step5_pack": pack_summary,
        "step6_verify": verify_summary,
        "total_elapsed_s": round(time.perf_counter() - t_all, 2),
    }
    print("FINAL_PIPELINE_SUMMARY:")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
