#!/usr/bin/env python3
"""Visual Check: programmatic visual, normal-map, 3D mesh, clay-render, contact-sheet, and live web UI inspector."""

from __future__ import annotations

import argparse
import json
import math
import struct
import sys
from collections import Counter, deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont


@dataclass(frozen=True, slots=True)
class Issue:
    code: str
    severity: str
    message: str


@dataclass(frozen=True, slots=True)
class DiffOpts:
    out_path: Path | None = None
    threshold: float = 0.1
    max_delta_e: float = 5.0
    region: tuple[float, float, float, float] | None = None
    normal_map: bool = False
    contract: Path | None = None


def _load_rgb(path: Path) -> np.ndarray:
    with Image.open(path) as img:
        return np.asarray(img.convert("RGB"), dtype=np.float32)


def _crop_region(arr: np.ndarray, region: tuple[float, float, float, float] | None) -> np.ndarray:
    if region is None:
        return arr
    h, w = arr.shape[:2]
    x0, y0, x1, y1 = region
    if max(x0, y0, x1, y1) <= 1.0:
        x0, x1, y0, y1 = x0 * w, x1 * w, y0 * h, y1 * h
    ix0, ix1 = max(0, min(w - 1, int(round(x0)))), max(1, min(w, int(round(x1))))
    iy0, iy1 = max(0, min(h - 1, int(round(y0)))), max(1, min(h, int(round(y1))))
    return arr[iy0:iy1, ix0:ix1]


def _box_blur(arr: np.ndarray, radius: int = 3) -> np.ndarray:
    """Fast separable 2D box blur using pure numpy (no scipy required)."""
    if radius <= 0:
        return arr.copy()
    k = 2 * radius + 1
    p = np.pad(arr, ((radius, radius), (0, 0)) if arr.ndim == 2 else ((radius, radius), (0, 0), (0, 0)), mode="edge")
    cs = np.cumsum(np.pad(p, ((1, 0), (0, 0)) if arr.ndim == 2 else ((1, 0), (0, 0), (0, 0)), mode="constant"), axis=0)
    tmp = (cs[k:] - cs[:-k]) / float(k)
    p2 = np.pad(tmp, ((0, 0), (radius, radius)) if arr.ndim == 2 else ((0, 0), (radius, radius), (0, 0)), mode="edge")
    cs2 = np.cumsum(np.pad(p2, ((0, 0), (1, 0)) if arr.ndim == 2 else ((0, 0), (1, 0), (0, 0)), mode="constant"), axis=1)
    return (cs2[:, k:] - cs2[:, :-k]) / float(k)


def _rgb_to_lab(rgb: np.ndarray) -> np.ndarray:
    """Vectorized sRGB [0..255] -> CIELAB (D65)."""
    lin = rgb / 255.0
    lin = np.where(lin <= 0.04045, lin / 12.92, ((lin + 0.055) / 1.055) ** 2.4)
    r, g, b = lin[..., 0], lin[..., 1], lin[..., 2]
    x = (r * 0.4124564 + g * 0.3575761 + b * 0.1804375) / 0.95047
    y = (r * 0.2126729 + g * 0.7151522 + b * 0.0721750) / 1.00000
    z = (r * 0.0193339 + g * 0.1191920 + b * 0.9503041) / 1.08883
    eps, kappa = 216.0 / 24389.0, 24389.0 / 27.0
    fx = np.where(x > eps, np.cbrt(np.maximum(x, 0.0)), (kappa * x + 16.0) / 116.0)
    fy = np.where(y > eps, np.cbrt(np.maximum(y, 0.0)), (kappa * y + 16.0) / 116.0)
    fz = np.where(z > eps, np.cbrt(np.maximum(z, 0.0)), (kappa * z + 16.0) / 116.0)
    return np.stack([116.0 * fy - 16.0, 500.0 * (fx - fy), 200.0 * (fy - fz)], axis=-1)


def _yiq_delta(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """Kotsarenko-Ramos YIQ perceptual color distance (pixelmatch formula)."""
    dr, dg, db = a[..., 0] - b[..., 0], a[..., 1] - b[..., 1], a[..., 2] - b[..., 2]
    y = dr * 0.29889531 + dg * 0.58662247 + db * 0.11448223
    i = dr * 0.59597799 - dg * 0.27417610 - db * 0.32180189
    q = dr * 0.21147017 - dg * 0.52261711 + db * 0.31114694
    return 0.5053 * y * y + 0.299 * i * i + 0.1957 * q * q


def _sobel_edges(gray: np.ndarray) -> np.ndarray:
    p = np.pad(gray, 1, mode="edge")
    gx = -p[:-2, :-2] + p[:-2, 2:] - 2 * p[1:-1, :-2] + 2 * p[1:-1, 2:] - p[2:, :-2] + p[2:, 2:]
    gy = -p[:-2, :-2] - 2 * p[:-2, 1:-1] - p[:-2, 2:] + p[2:, :-2] + 2 * p[2:, 1:-1] + p[2:, 2:]
    return np.hypot(gx, gy)


def _ssim_gray(a: np.ndarray, b: np.ndarray) -> float:
    """Fast block-wise SSIM over luminance [0..255]."""
    c1, c2 = (0.01 * 255.0) ** 2, (0.03 * 255.0) ** 2
    h, w = a.shape
    bh, bw = max(1, h // 8), max(1, w // 8)
    scores: list[float] = []
    for r in range(0, h - bh + 1, bh):
        for c in range(0, w - bw + 1, bw):
            pa, pb = a[r:r + bh, c:c + bw], b[r:r + bh, c:c + bw]
            ma, mb = float(pa.mean()), float(pb.mean())
            va, vb = float(pa.var()), float(pb.var())
            cov = float(((pa - ma) * (pb - mb)).mean())
            num = (2 * ma * mb + c1) * (2 * cov + c2)
            den = (ma * ma + mb * mb + c1) * (va + vb + c2)
            scores.append(num / den if den > 0 else 1.0)
    return float(sum(scores) / max(1, len(scores)))


def _roughness_ratio(ref_gray: np.ndarray, cand_gray: np.ndarray) -> float:
    """High-frequency detail ratio: cand / ref (1.0 = matched, >1.3 = lumpy/noisy, <0.75 = over-smoothed)."""
    r_hf = float(np.abs(ref_gray - _box_blur(ref_gray, radius=3)).mean())
    c_hf = float(np.abs(cand_gray - _box_blur(cand_gray, radius=3)).mean())
    return round(c_hf / max(r_hf, 1e-4), 3) if r_hf > 0.2 else 1.0


def _normal_map_metrics(ref_rgb: np.ndarray, cand_rgb: np.ndarray) -> tuple[dict[str, float], np.ndarray]:
    """Compare two RGB-encoded normal maps: angle median, <15 deg share, roughness ratio, and error heatmap."""
    def to_unit(arr: np.ndarray) -> np.ndarray:
        v = arr / 127.5 - 1.0
        n = np.maximum(np.linalg.norm(v, axis=-1, keepdims=True), 1e-6)
        return v / n

    rn, cn = to_unit(ref_rgb), to_unit(cand_rgb)
    valid = (np.linalg.norm(ref_rgb / 127.5 - 1.0, axis=-1) > 0.2) & (np.linalg.norm(cand_rgb / 127.5 - 1.0, axis=-1) > 0.2)
    ang = np.degrees(np.arccos(np.clip((rn * cn).sum(axis=-1), -1.0, 1.0)))
    sel = ang[valid] if valid.any() else ang.ravel()

    r_blur, c_blur = to_unit(_box_blur(rn, 3) * 127.5 + 127.5), to_unit(_box_blur(cn, 3) * 127.5 + 127.5)
    r_ang = np.degrees(np.arccos(np.clip((rn * r_blur).sum(axis=-1), -1.0, 1.0)))
    c_ang = np.degrees(np.arccos(np.clip((cn * c_blur).sum(axis=-1), -1.0, 1.0)))
    r_mean = float(r_ang[valid].mean()) if valid.any() else float(r_ang.mean())
    c_mean = float(c_ang[valid].mean()) if valid.any() else float(c_ang.mean())

    t = np.clip(ang / 45.0, 0.0, 1.0)
    heat = (np.stack([t, 1.5 * t * (1.0 - t) + 0.15 * (1.0 - t), 1.0 - t], axis=-1) * 255.0).astype(np.uint8)
    heat[~valid] = 18
    return {
        "normal_med_deg": round(float(np.median(sel)), 2),
        "normal_p15_pct": round(float((sel < 15.0).mean() * 100.0), 1),
        "normal_rough_ratio": round(c_mean / max(r_mean, 1e-4), 3),
    }, heat


def _font(size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    for p in (
        "C:/Windows/Fonts/segoeui.ttf",
        "C:/Windows/Fonts/arial.ttf",
        "/System/Library/Fonts/HelveticaNeue.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ):
        if Path(p).is_file():
            try:
                return ImageFont.truetype(p, size)
            except OSError:
                pass
    return ImageFont.load_default()


def _compose_sheet(panels: list[tuple[str, Image.Image]], title: str, subtitle: str, out_path: Path, tile_h: int = 360) -> None:
    resized: list[tuple[str, Image.Image]] = []
    for label, im in panels:
        w = max(1, int(round(im.width * tile_h / max(1, im.height))))
        resized.append((label, im.convert("RGB").resize((w, tile_h), Image.Resampling.LANCZOS)))
    pad, gap, head, lab_h = 14, 10, 56, 24
    total_w = sum(im.width for _, im in resized) + gap * max(0, len(resized) - 1) + 2 * pad
    total_h = head + lab_h + tile_h + 2 * pad
    canvas = Image.new("RGB", (max(total_w, 480), total_h), (18, 18, 22))
    draw = ImageDraw.Draw(canvas)
    draw.text((pad, 10), title, font=_font(18), fill=(238, 238, 242))
    draw.text((pad, 34), subtitle[:160], font=_font(12), fill=(170, 174, 184))
    x = pad
    for label, im in resized:
        draw.text((x, head), label, font=_font(13), fill=(195, 200, 210))
        canvas.paste(im, (x, head + lab_h))
        x += im.width + gap
    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path)


def _dominant_palette(rgb: np.ndarray, k: int = 6) -> list[dict[str, Any]]:
    small = Image.fromarray(rgb.astype(np.uint8)).resize((128, 128), Image.Resampling.BILINEAR)
    quant = small.quantize(colors=k, method=Image.Quantize.MEDIANCUT)
    pal = quant.getpalette() or []
    counts = Counter(quant.getdata())
    total = sum(counts.values()) or 1
    out: list[dict[str, Any]] = []
    for idx, cnt in counts.most_common(k):
        r, g, b = pal[idx * 3], pal[idx * 3 + 1], pal[idx * 3 + 2]
        lab = _rgb_to_lab(np.array([[[r, g, b]]], dtype=np.float32))[0, 0]
        out.append({
            "hex": f"#{r:02X}{g:02X}{b:02X}",
            "rgb": [r, g, b],
            "lab": [round(float(lab[0]), 1), round(float(lab[1]), 1), round(float(lab[2]), 1)],
            "pct": round(100.0 * cnt / total, 1),
        })
    return out


def _spatial_grid(a_lab: np.ndarray, b_lab: np.ndarray, cells: int = 4) -> list[dict[str, Any]]:
    h, w, _ = a_lab.shape
    ch, cw = max(1, h // cells), max(1, w // cells)
    de = np.linalg.norm(a_lab - b_lab, axis=-1)
    dl = b_lab[..., 0] - a_lab[..., 0]
    zones: list[dict[str, Any]] = []
    for r in range(cells):
        for c in range(cells):
            r0, r1 = r * ch, h if r == cells - 1 else (r + 1) * ch
            c0, c1 = c * cw, w if c == cells - 1 else (c + 1) * cw
            zones.append({
                "cell": f"r{r + 1}c{c + 1}",
                "mean_delta_e": round(float(de[r0:r1, c0:c1].mean()), 2),
                "luma_shift": round(float(dl[r0:r1, c0:c1].mean()), 2),
            })
    zones.sort(key=lambda z: z["mean_delta_e"], reverse=True)
    return zones


def _apply_contract(metrics: dict[str, Any], contract_path: Path | None, issues: list[Issue]) -> None:
    if contract_path is None:
        return
    rules = json.loads(contract_path.read_text(encoding="utf-8"))
    checks = [
        ("max_delta_e", "mean_delta_e", "<="),
        ("min_ssim", "ssim", ">="),
        ("min_edge_iou", "edge_iou", ">="),
        ("max_normal_med_deg", "normal_med_deg", "<="),
        ("max_tris", "triangles", "<="),
        ("max_chamfer_per_mille", "chamfer_mean_per_mille", "<="),
    ]
    for ck, mk, op in checks:
        if ck in rules and mk in metrics:
            val, lim = float(metrics[mk]), float(rules[ck])
            ok = (val <= lim) if op == "<=" else (val >= lim)
            if not ok:
                issues.append(Issue("CONTRACT-FAIL", "error", f"Contract {ck} ({op} {lim}) failed: {mk}={val}"))
    if "rough_ratio_range" in rules and "rough_ratio" in metrics:
        lo, hi = rules["rough_ratio_range"]
        val = float(metrics["rough_ratio"])
        if not (lo <= val <= hi):
            issues.append(Issue("CONTRACT-FAIL", "error", f"Contract rough_ratio_range [{lo}, {hi}] failed: {val}"))
    if rules.get("require_watertight") and "watertight" in metrics and not metrics["watertight"]:
        issues.append(Issue("CONTRACT-FAIL", "error", "Contract require_watertight failed"))


def run_spec(image_path: Path, colors: int = 6) -> dict[str, Any]:
    rgb = _load_rgb(image_path)
    h, w, _ = rgb.shape
    lab = _rgb_to_lab(rgb)
    luma = lab[..., 0]
    edges = _sobel_edges(luma)
    edge_density = float((edges > 25.0).mean() * 100.0)
    return {
        "file": str(image_path),
        "width": w,
        "height": h,
        "aspect_ratio": round(w / max(1, h), 3),
        "luma_mean": round(float(luma.mean()), 1),
        "luma_std": round(float(luma.std()), 1),
        "edge_density_pct": round(edge_density, 2),
        "palette": _dominant_palette(rgb, k=colors),
    }


def run_diff(ref_path: Path, cand_path: Path, opts: DiffOpts | None = None) -> tuple[dict[str, Any], list[Issue]]:
    cfg = opts or DiffOpts()
    ref = _crop_region(_load_rgb(ref_path), cfg.region)
    cand = _crop_region(_load_rgb(cand_path), cfg.region)
    issues: list[Issue] = []

    if ref.shape != cand.shape:
        issues.append(Issue("DIFF-SIZE", "warn", f"Size mismatch: ref {ref.shape[1]}x{ref.shape[0]} vs cand {cand.shape[1]}x{cand.shape[0]} (resized cand)"))
        resized = Image.fromarray(cand.astype(np.uint8)).resize((ref.shape[1], ref.shape[0]), Image.Resampling.LANCZOS)
        cand = np.asarray(resized, dtype=np.float32)

    yiq = _yiq_delta(ref, cand)
    diff_mask = yiq > (35215.0 * cfg.threshold * cfg.threshold)
    yiq_diff_pct = float(diff_mask.mean() * 100.0)

    ref_lab, cand_lab = _rgb_to_lab(ref), _rgb_to_lab(cand)
    de = np.linalg.norm(ref_lab - cand_lab, axis=-1)
    mean_de, p95_de = float(de.mean()), float(np.percentile(de, 95))

    ref_gray = ref[..., 0] * 0.299 + ref[..., 1] * 0.587 + ref[..., 2] * 0.114
    cand_gray = cand[..., 0] * 0.299 + cand[..., 1] * 0.587 + cand[..., 2] * 0.114
    mse = float(((ref - cand) ** 2).mean())
    psnr = 99.9 if mse < 1e-6 else float(10.0 * math.log10((255.0 ** 2) / mse))
    ssim = _ssim_gray(ref_gray, cand_gray)
    rough_ratio = _roughness_ratio(ref_gray, cand_gray)

    e_ref = _sobel_edges(ref_gray) > 40.0
    e_cand = _sobel_edges(cand_gray) > 40.0
    union = int((e_ref | e_cand).sum())
    edge_iou = 1.0 if union == 0 else float(int((e_ref & e_cand).sum()) / union)
    worst_cells = _spatial_grid(ref_lab, cand_lab, cells=4)[:4]

    metrics: dict[str, Any] = {
        "ref": str(ref_path), "cand": str(cand_path),
        "yiq_diff_pct": round(yiq_diff_pct, 2),
        "mean_delta_e": round(mean_de, 2), "p95_delta_e": round(p95_de, 2),
        "ssim": round(ssim, 4), "psnr_db": round(psnr, 2),
        "edge_iou": round(edge_iou, 4), "rough_ratio": rough_ratio,
        "worst_cells_4x4": worst_cells,
        "heatmap": str(cfg.out_path) if cfg.out_path else None,
    }

    extra_panel: tuple[str, Image.Image] | None = None
    if cfg.normal_map:
        nm_stats, nm_heat = _normal_map_metrics(ref, cand)
        metrics.update(nm_stats)
        extra_panel = ("Normal Error (0-45 deg)", Image.fromarray(nm_heat))
    else:
        sil = np.full(ref.shape, 20, dtype=np.uint8)
        sil[e_ref & e_cand] = (160, 160, 160)
        sil[e_ref & ~e_cand] = (40, 220, 90)
        sil[~e_ref & e_cand] = (240, 60, 170)
        extra_panel = ("Edges (green missing, pink extra)", Image.fromarray(sil))

    if cfg.out_path is not None:
        overlay = (cand * 0.45).astype(np.uint8)
        overlay[diff_mask] = np.array([255, 48, 48], dtype=np.uint8)
        sub = (
            f"Delta-E {mean_de:.2f} (p95 {p95_de:.1f}) | SSIM {ssim:.3f} | Edge IoU {edge_iou:.3f} | "
            f"Roughness x{rough_ratio:.2f} | YIQ diff {yiq_diff_pct:.1f}% | Worst {worst_cells[0]['cell']}"
        )
        panels = [
            ("Reference", Image.fromarray(ref.astype(np.uint8))),
            ("Candidate", Image.fromarray(cand.astype(np.uint8))),
            ("YIQ Diff Mask", Image.fromarray(overlay)),
            extra_panel,
        ]
        _compose_sheet(panels, "Visual Check — Diagnostic Sheet", sub, cfg.out_path)

    if mean_de > cfg.max_delta_e:
        issues.append(Issue("DIFF-COLOR", "error", f"Mean CIELAB Delta-E {mean_de:.2f} > {cfg.max_delta_e}"))
    if ssim < 0.90:
        issues.append(Issue("DIFF-SSIM", "warn", f"SSIM {ssim:.3f} < 0.90"))
    if edge_iou < 0.70:
        issues.append(Issue("DIFF-SILHOUETTE", "warn", f"Edge/silhouette IoU {edge_iou:.3f} < 0.70"))
    if rough_ratio > 1.35 or rough_ratio < 0.65:
        issues.append(Issue("DIFF-ROUGHNESS", "warn", f"Roughness ratio {rough_ratio:.2f} outside [0.65, 1.35]"))
    _apply_contract(metrics, cfg.contract, issues)
    return metrics, issues


def _parse_obj(path: Path) -> tuple[np.ndarray, np.ndarray, int]:
    verts: list[tuple[float, float, float]] = []
    faces: list[tuple[int, int, int]] = []
    uvs = 0
    for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = ln.strip().split()
        if not parts:
            continue
        if parts[0] == "v" and len(parts) >= 4:
            verts.append((float(parts[1]), float(parts[2]), float(parts[3])))
        elif parts[0] == "vt":
            uvs += 1
        elif parts[0] == "f" and len(parts) >= 4:
            idxs = [int(tok.split("/")[0]) - 1 for tok in parts[1:]]
            for i in range(1, len(idxs) - 1):
                faces.append((idxs[0], idxs[i], idxs[i + 1]))
    return np.array(verts, dtype=np.float64), np.array(faces, dtype=np.int64), uvs


def _parse_stl_binary(raw: bytes, tri_count: int) -> tuple[np.ndarray, np.ndarray, int]:
    verts: list[tuple[float, float, float]] = []
    faces: list[tuple[int, int, int]] = []
    vmap: dict[tuple[float, float, float], int] = {}
    off = 84
    for _ in range(tri_count):
        vals = struct.unpack_from("<12f", raw, off)
        off += 50
        tri: list[int] = []
        for k in (3, 6, 9):
            pt = (round(vals[k], 6), round(vals[k + 1], 6), round(vals[k + 2], 6))
            idx = vmap.setdefault(pt, len(verts))
            if idx == len(verts):
                verts.append(pt)
            tri.append(idx)
        faces.append((tri[0], tri[1], tri[2]))
    return np.array(verts, dtype=np.float64), np.array(faces, dtype=np.int64), 0


def _parse_stl(path: Path) -> tuple[np.ndarray, np.ndarray, int]:
    raw = path.read_bytes()
    if len(raw) >= 84:
        tri_count = struct.unpack_from("<I", raw, 80)[0]
        if 84 + tri_count * 50 == len(raw):
            return _parse_stl_binary(raw, tri_count)
    verts_a: list[tuple[float, float, float]] = []
    faces_a: list[tuple[int, int, int]] = []
    vmap_a: dict[tuple[float, float, float], int] = {}
    cur: list[int] = []
    for ln in raw.decode("utf-8", errors="replace").splitlines():
        parts = ln.strip().split()
        if len(parts) != 4 or parts[0].lower() != "vertex":
            continue
        pt = (round(float(parts[1]), 6), round(float(parts[2]), 6), round(float(parts[3]), 6))
        idx = vmap_a.setdefault(pt, len(verts_a))
        if idx == len(verts_a):
            verts_a.append(pt)
        cur.append(idx)
        if len(cur) == 3:
            faces_a.append((cur[0], cur[1], cur[2]))
            cur = []
    return np.array(verts_a, dtype=np.float64), np.array(faces_a, dtype=np.int64), 0


def _load_mesh(mesh_path: Path) -> tuple[np.ndarray, np.ndarray, int]:
    ext = mesh_path.suffix.lower()
    if ext == ".obj":
        return _parse_obj(mesh_path)
    if ext == ".stl":
        return _parse_stl(mesh_path)
    try:
        import trimesh  # type: ignore[import-not-found]
        m = trimesh.load(mesh_path, force="mesh")
        return np.asarray(m.vertices, dtype=np.float64), np.asarray(m.faces, dtype=np.int64), len(getattr(m.visual, "uv", []) or [])
    except ImportError as exc:
        raise RuntimeError(f"Format '{ext}' needs optional 'trimesh' package (OBJ/STL work zero-dep)") from exc


def _count_components(n_verts: int, faces: np.ndarray) -> int:
    adj: list[list[int]] = [[] for _ in range(n_verts)]
    used = np.zeros(n_verts, dtype=bool)
    for a, b, c in faces:
        ia, ib, ic = int(a), int(b), int(c)
        used[ia] = used[ib] = used[ic] = True
        adj[ia].extend((ib, ic))
        adj[ib].extend((ia, ic))
        adj[ic].extend((ia, ib))
    seen = np.zeros(n_verts, dtype=bool)
    comps = 0
    for start in range(n_verts):
        if not used[start] or seen[start]:
            continue
        comps += 1
        q: deque[int] = deque([start])
        seen[start] = True
        while q:
            u = q.popleft()
            for v in adj[u]:
                if not seen[v]:
                    seen[v] = True
                    q.append(v)
    return comps


def _symmetry_x_score(verts: np.ndarray, extent: float) -> float:
    """Measure X-bilateral symmetry around bounding-box center (1.0 = exact mirror)."""
    cx = 0.5 * (verts[:, 0].min() + verts[:, 0].max())
    pts = verts if len(verts) <= 1500 else verts[np.linspace(0, len(verts) - 1, 1500, dtype=int)]
    mir = pts.copy()
    mir[:, 0] = 2.0 * cx - mir[:, 0]
    dists = np.sqrt(((mir[:, None, :] - pts[None, :, :]) ** 2).sum(axis=-1)).min(axis=1)
    return round(float(max(0.0, 1.0 - (dists.mean() / max(extent, 1e-6)) * 5.0)), 3)


def _chamfer_per_mille(va: np.ndarray, vb: np.ndarray, extent: float) -> tuple[float, float]:
    sa = va if len(va) <= 2000 else va[np.linspace(0, len(va) - 1, 2000, dtype=int)]
    sb = vb if len(vb) <= 2000 else vb[np.linspace(0, len(vb) - 1, 2000, dtype=int)]
    d_ab = np.sqrt(((sa[:, None, :] - sb[None, :, :]) ** 2).sum(axis=-1)).min(axis=1)
    d_ba = np.sqrt(((sb[:, None, :] - sa[None, :, :]) ** 2).sum(axis=-1)).min(axis=1)
    both = np.concatenate([d_ab, d_ba]) / max(extent, 1e-6) * 1000.0
    return round(float(both.mean()), 2), round(float(np.percentile(both, 95)), 2)


def _render_clay_view(verts: np.ndarray, faces: np.ndarray, yaw_deg: float, pitch_deg: float, size: int = 280) -> Image.Image:
    """Zero-dep software z-buffer clay renderer (pure numpy + Pillow)."""
    ctr = 0.5 * (verts.min(axis=0) + verts.max(axis=0))
    scale = 1.0 / max(float(np.linalg.norm(verts.max(axis=0) - verts.min(axis=0))), 1e-6)
    v = (verts - ctr) * scale
    ry, rp = math.radians(yaw_deg), math.radians(pitch_deg)
    cy, sy, cp, sp = math.cos(ry), math.sin(ry), math.cos(rp), math.sin(rp)
    rot_y = np.array([[cy, 0.0, sy], [0.0, 1.0, 0.0], [-sy, 0.0, cy]])
    rot_x = np.array([[1.0, 0.0, 0.0], [0.0, cp, -sp], [0.0, sp, cp]])
    vr = v @ rot_y.T @ rot_x.T

    p0, p1, p2 = vr[faces[:, 0]], vr[faces[:, 1]], vr[faces[:, 2]]
    fn = np.cross(p1 - p0, p2 - p0)
    fl = np.maximum(np.linalg.norm(fn, axis=1, keepdims=True), 1e-12)
    fn = fn / fl

    sx = (vr[:, 0] * 1.45 + 0.5) * size
    sy_c = (0.5 - vr[:, 1] * 1.45) * size
    sz = vr[:, 2]
    t_x, t_y, t_z = sx[faces], sy_c[faces], sz[faces]

    l1 = np.array([-0.45, 0.55, 0.70])
    l1 /= np.linalg.norm(l1)
    l2 = np.array([0.60, -0.10, 0.80])
    l2 /= np.linalg.norm(l2)
    shade = np.clip(fn @ l1, 0.0, 1.0) * 0.72 + np.clip(fn @ l2, 0.0, 1.0) * 0.20 + 0.18
    rim = np.clip(1.0 - np.abs(fn[:, 2]), 0.0, 1.0) ** 3 * 0.15
    cols = np.clip((shade + rim)[:, None] * np.array([212.0, 192.0, 168.0]), 0.0, 255.0).astype(np.uint8)

    zbuf = np.full((size, size), -np.inf, dtype=np.float32)
    img = np.full((size, size, 3), (22, 22, 26), dtype=np.uint8)
    order = np.argsort(t_z.mean(axis=1))
    for fid in order:
        if fn[fid, 2] <= -0.05:
            continue
        x0, x1, x2 = t_x[fid]
        y0, y1, y2 = t_y[fid]
        den = (y1 - y2) * (x0 - x2) + (x2 - x1) * (y0 - y2)
        if abs(den) < 1e-6:
            continue
        ix0, ix1 = max(0, int(math.floor(min(x0, x1, x2)))), min(size - 1, int(math.ceil(max(x0, x1, x2))))
        iy0, iy1 = max(0, int(math.floor(min(y0, y1, y2)))), min(size - 1, int(math.ceil(max(y0, y1, y2))))
        if ix1 < ix0 or iy1 < iy0:
            continue
        gx, gy = np.meshgrid(np.arange(ix0, ix1 + 1) + 0.5, np.arange(iy0, iy1 + 1) + 0.5)
        w0 = ((y1 - y2) * (gx - x2) + (x2 - x1) * (gy - y2)) / den
        w1 = ((y2 - y0) * (gx - x2) + (x0 - x2) * (gy - y2)) / den
        w2 = 1.0 - w0 - w1
        hit = (w0 >= -1e-4) & (w1 >= -1e-4) & (w2 >= -1e-4)
        if not hit.any():
            continue
        zz = w0 * t_z[fid, 0] + w1 * t_z[fid, 1] + w2 * t_z[fid, 2]
        sub_z = zbuf[iy0:iy1 + 1, ix0:ix1 + 1]
        upd = hit & (zz > sub_z)
        if upd.any():
            sub_z[upd] = zz[upd]
            img[iy0:iy1 + 1, ix0:ix1 + 1][upd] = cols[fid]
    return Image.fromarray(img)


def run_mesh(
    mesh_path: Path,
    max_tris: int | None = None,
    target_dims: tuple[float, float, float] | None = None,
    ref_mesh: Path | None = None,
    render_sheet: Path | None = None,
    contract: Path | None = None,
) -> tuple[dict[str, Any], list[Issue]]:
    verts, faces, uv_count = _load_mesh(mesh_path)
    issues: list[Issue] = []
    if len(verts) == 0 or len(faces) == 0:
        return {"file": str(mesh_path), "vertices": len(verts), "triangles": len(faces)}, [Issue("MESH-EMPTY", "error", "Mesh has no geometry")]

    vmin, vmax = verts.min(axis=0), verts.max(axis=0)
    dims = vmax - vmin
    center = (vmin + vmax) * 0.5
    extent = float(dims.max())

    p0, p1, p2 = verts[faces[:, 0]], verts[faces[:, 1]], verts[faces[:, 2]]
    areas = 0.5 * np.linalg.norm(np.cross(p1 - p0, p2 - p0), axis=1)
    degenerate = int((areas < 1e-10).sum())
    signed_vol = float(np.einsum("ij,ij->i", p0, np.cross(p1, p2)).sum() / 6.0)

    edges: Counter[tuple[int, int]] = Counter()
    for a, b, c in faces:
        for u, v in ((int(a), int(b)), (int(b), int(c)), (int(c), int(a))):
            edges[(u, v) if u < v else (v, u)] += 1
    boundary_edges = sum(1 for cnt in edges.values() if cnt == 1)
    non_manifold = sum(1 for cnt in edges.values() if cnt > 2)
    watertight = boundary_edges == 0 and non_manifold == 0
    components = _count_components(len(verts), faces)
    sym_x = _symmetry_x_score(verts, extent)

    if degenerate > 0:
        issues.append(Issue("MESH-DEGENERATE", "warn", f"{degenerate} zero-area degenerate triangle(s)"))
    if non_manifold > 0:
        issues.append(Issue("MESH-NONMANIFOLD", "error", f"{non_manifold} non-manifold edge(s)"))
    if not watertight:
        issues.append(Issue("MESH-OPEN", "warn", f"Not watertight ({boundary_edges} open boundary edges)"))
    elif signed_vol < 0:
        issues.append(Issue("MESH-WINDING", "error", f"Inverted face winding (signed_volume={signed_vol:.5f} < 0)"))
    if components > 1:
        issues.append(Issue("MESH-LOOSE-PARTS", "warn", f"{components} disconnected components (check for floating specks)"))
    if max_tris is not None and len(faces) > max_tris:
        issues.append(Issue("MESH-POLY-BUDGET", "error", f"{len(faces)} triangles exceeds budget {max_tris}"))
    if target_dims is not None:
        delta = [round(float(dims[i] - target_dims[i]), 4) for i in range(3)]
        if any(abs(d) > 0.05 * max(target_dims[i], 1e-3) for i, d in enumerate(delta)):
            issues.append(Issue("MESH-SCALE", "warn", f"Bounds delta vs target {list(target_dims)}: {delta}"))

    metrics: dict[str, Any] = {
        "file": str(mesh_path), "vertices": int(len(verts)), "triangles": int(len(faces)),
        "dims_xyz": [round(float(d), 4) for d in dims], "center_xyz": [round(float(c), 4) for c in center],
        "surface_area": round(float(areas.sum()), 4), "signed_volume": round(signed_vol, 5),
        "degenerate_tris": degenerate, "boundary_edges": boundary_edges, "non_manifold_edges": non_manifold,
        "watertight": watertight, "connected_components": components, "symmetry_x": sym_x, "uv_count": uv_count,
    }
    if ref_mesh is not None:
        rv, _, _ = _load_mesh(ref_mesh)
        c_mean, c_p95 = _chamfer_per_mille(verts, rv, extent)
        metrics["chamfer_mean_per_mille"] = c_mean
        metrics["chamfer_p95_per_mille"] = c_p95
    if render_sheet is not None:
        views = [("Front 0", 0, 5), ("3/4 +45", 45, 15), ("Side +90", 90, 5), ("Back 180", 180, 5)]
        panels = [(lbl, _render_clay_view(verts, faces, yaw, pitch)) for lbl, yaw, pitch in views]
        sub = f"tris={len(faces)} | watertight={watertight} | comps={components} | sym_x={sym_x} | dims={metrics['dims_xyz']}"
        _compose_sheet(panels, f"Mesh Clay Inspection — {mesh_path.name}", sub, render_sheet, tile_h=280)
        metrics["render_sheet"] = str(render_sheet)
    _apply_contract(metrics, contract, issues)
    return metrics, issues


def run_sheet(images: list[Path], out_path: Path, labels: list[str], title: str, crop: tuple[float, float, float, float] | None) -> dict[str, Any]:
    panels: list[tuple[str, Image.Image]] = []
    for idx, p in enumerate(images):
        arr = _crop_region(_load_rgb(p), crop)
        lbl = labels[idx] if idx < len(labels) else p.stem
        panels.append((lbl, Image.fromarray(arr.astype(np.uint8))))
    sub = f"{len(panels)} panel(s)" + (f" | crop={list(crop)}" if crop else "")
    _compose_sheet(panels, title, sub, out_path)
    return {"sheet": str(out_path), "panels": [lbl for lbl, _ in panels]}


UI_AUDIT_JS = """() => {
  const parseRgb = (s) => {
    const m = (s || '').match(/rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)(?:,\\s*([\\d.]+))?\\)/);
    return m ? [Number(m[1]), Number(m[2]), Number(m[3]), m[4] === undefined ? 1 : Number(m[4])] : null;
  };
  const relLum = ([r, g, b]) => [r, g, b].map(v => {
    v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4);
  }).reduce((acc, v, i) => acc + v * [0.2126, 0.7152, 0.0722][i], 0);
  const contrast = (c1, c2) => {
    const l1 = relLum(c1), l2 = relLum(c2);
    return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
  };
  const effBg = (el) => {
    let cur = el;
    while (cur && cur.nodeType === 1) {
      const bg = parseRgb(getComputedStyle(cur).backgroundColor);
      if (bg && bg[3] > 0.1) return bg;
      cur = cur.parentElement;
    }
    return [255, 255, 255, 1];
  };
  const lowContrast = [], tinyTargets = [], brokenImages = [], longLines = [], fonts = new Set();
  for (const img of document.querySelectorAll('img')) {
    if (!img.complete || img.naturalWidth === 0) brokenImages.push(img.src || img.alt || 'img');
  }
  for (const el of document.querySelectorAll('body *')) {
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) continue;
    const cs = getComputedStyle(el);
    if (cs.visibility === 'hidden' || cs.display === 'none' || Number(cs.opacity) === 0) continue;
    fonts.add(cs.fontFamily.split(',')[0].replace(/['"]/g, '').trim());
    if (['BUTTON', 'A', 'INPUT', 'SELECT'].includes(el.tagName) && (rect.width < 24 || rect.height < 24)) {
      tinyTargets.push({tag: el.tagName, text: (el.innerText || '').trim().slice(0, 30), w: Math.round(rect.width), h: Math.round(rect.height)});
    }
    if (el.tagName === 'P') {
      const txt = (el.innerText || '').trim();
      const px = parseFloat(cs.fontSize) || 16;
      const approxCh = Math.round(rect.width / (px * 0.52));
      if (txt.length > 90 && approxCh > 85) longLines.push({text: txt.slice(0, 30), ch: approxCh});
    }
    const directText = Array.from(el.childNodes).some(n => n.nodeType === 3 && n.textContent.trim().length > 0);
    if (directText) {
      const fg = parseRgb(cs.color), bg = effBg(el);
      if (fg && bg) {
        const ratio = contrast(fg, bg);
        const px = parseFloat(cs.fontSize) || 16;
        const minR = px >= 24 ? 3.0 : 4.5;
        if (ratio < minR) lowContrast.push({text: el.innerText.trim().slice(0, 30), ratio: Number(ratio.toFixed(2)), min: minR});
      }
    }
  }
  let hasReducedMotion = false, hasFocusStyle = false;
  for (const sheet of Array.from(document.styleSheets)) {
    try {
      for (const r of Array.from(sheet.cssRules || [])) {
        const txt = r.cssText || '';
        if (txt.includes('prefers-reduced-motion')) hasReducedMotion = true;
        if (txt.includes(':focus-visible') || txt.includes(':focus')) hasFocusStyle = true;
      }
    } catch (_) {}
  }
  return {
    overflow_x: document.documentElement.scrollWidth > window.innerWidth,
    scroll_width: document.documentElement.scrollWidth,
    inner_width: window.innerWidth,
    broken_images: brokenImages.slice(0, 10),
    low_contrast: lowContrast.slice(0, 10),
    tiny_targets: tinyTargets.slice(0, 10),
    long_lines: longLines.slice(0, 10),
    has_reduced_motion: hasReducedMotion,
    has_focus_style: hasFocusStyle,
    fonts: Array.from(fonts).slice(0, 10),
  };
}"""


def run_ui(
    target: str,
    viewport: tuple[int, int],
    screenshot_path: Path | None = None,
    ref_path: Path | None = None,
    diff_out: Path | None = None,
    contract: Path | None = None,
) -> tuple[dict[str, Any], list[Issue]]:
    from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]

    url = target if target.startswith(("http://", "https://", "file://")) else Path(target).resolve().as_uri()
    console_errors: list[str] = []
    issues: list[Issue] = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": viewport[0], "height": viewport[1]})
        page.on("pageerror", lambda err: console_errors.append(str(err)))
        page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
        page.goto(url, wait_until="networkidle", timeout=30000)
        audit = page.evaluate(UI_AUDIT_JS)
        shot_target = screenshot_path or (Path(ref_path).with_suffix(".cand.png") if ref_path else None)
        if shot_target is not None:
            shot_target.parent.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(shot_target), full_page=False)
        browser.close()

    if audit["overflow_x"]:
        issues.append(Issue("UI-OVERFLOW-X", "error", f"Horizontal overflow: scrollWidth {audit['scroll_width']} > viewport {audit['inner_width']}"))
    if audit["broken_images"]:
        issues.append(Issue("UI-BROKEN-IMG", "error", f"{len(audit['broken_images'])} broken image(s)"))
    if audit["low_contrast"]:
        issues.append(Issue("UI-CONTRAST", "error", f"{len(audit['low_contrast'])} low-contrast text element(s) (e.g. {audit['low_contrast'][0]})"))
    if audit["tiny_targets"]:
        issues.append(Issue("UI-HIT-TARGET", "warn", f"{len(audit['tiny_targets'])} interactive target(s) under 24x24px"))
    if audit.get("long_lines"):
        issues.append(Issue("UI-LINE-LENGTH", "warn", f"{len(audit['long_lines'])} body paragraph(s) wider than ~85ch (e.g. {audit['long_lines'][0]})"))
    if console_errors:
        issues.append(Issue("UI-CONSOLE-ERR", "error", f"{len(console_errors)} console/page error(s): {console_errors[0][:80]}"))

    result: dict[str, Any] = {"target": url, "viewport": f"{viewport[0]}x{viewport[1]}", "audit": audit, "console_errors": console_errors[:10]}
    if ref_path is not None and shot_target is not None:
        diff_metrics, diff_issues = run_diff(ref_path, shot_target, DiffOpts(out_path=diff_out, contract=contract))
        result["diff"] = diff_metrics
        issues.extend(diff_issues)
    return result, issues


def _parse_dims(raw: str) -> tuple[float, float, float]:
    parts = [float(x.strip()) for x in raw.split(",")]
    if len(parts) != 3:
        raise argparse.ArgumentTypeError("Expected W,H,D (3 comma-separated floats)")
    return (parts[0], parts[1], parts[2])


def _parse_box(raw: str) -> tuple[float, float, float, float]:
    parts = [float(x.strip()) for x in raw.split(",")]
    if len(parts) != 4:
        raise argparse.ArgumentTypeError("Expected x0,y0,x1,y1 (4 comma-separated floats)")
    return (parts[0], parts[1], parts[2], parts[3])


def _parse_viewport(raw: str) -> tuple[int, int]:
    w, h = raw.lower().split("x")
    return (int(w), int(h))


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Visual Check: programmatic visual, normal-map, 3D mesh, clay-render, sheet, and web UI inspector.")
    ap.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_spec = sub.add_parser("spec", help="Extract quantitative color/luma/edge spec from a reference image")
    p_spec.add_argument("image", type=Path)
    p_spec.add_argument("--colors", type=int, default=6)

    p_diff = sub.add_parser("diff", help="Compare reference and candidate (YIQ, Delta-E, SSIM, Edge IoU, Roughness, 4x4 grid, labeled sheet)")
    p_diff.add_argument("ref", type=Path)
    p_diff.add_argument("cand", type=Path)
    p_diff.add_argument("--out", type=Path, default=None, help="Save labeled 4-panel diagnostic sheet PNG")
    p_diff.add_argument("--threshold", type=float, default=0.1)
    p_diff.add_argument("--max-delta-e", type=float, default=5.0)
    p_diff.add_argument("--region", type=_parse_box, default=None, help="Optional crop box x0,y0,x1,y1 (0..1 fractions or px)")
    p_diff.add_argument("--normal-map", action="store_true", help="Compute angular normal error (median deg, <15 deg share, heatmap)")
    p_diff.add_argument("--contract", type=Path, default=None, help="Optional acceptance.json contract thresholds")

    p_mesh = sub.add_parser("mesh", help="Audit 3D mesh invariants, symmetry, Chamfer distance, and 4-angle clay render")
    p_mesh.add_argument("file", type=Path)
    p_mesh.add_argument("--max-tris", type=int, default=None)
    p_mesh.add_argument("--target-dims", type=_parse_dims, default=None, help="Expected W,H,D bounds")
    p_mesh.add_argument("--ref-mesh", type=Path, default=None, help="Optional ground-truth mesh for Chamfer distance (/1000)")
    p_mesh.add_argument("--render-sheet", type=Path, default=None, help="Render zero-dep 4-angle clay inspection sheet PNG")
    p_mesh.add_argument("--contract", type=Path, default=None, help="Optional acceptance.json contract thresholds")

    p_ui = sub.add_parser("ui", help="Audit live URL or HTML file (overflow, WCAG contrast, hit targets, console, optional ref diff)")
    p_ui.add_argument("target", help="URL or local HTML path")
    p_ui.add_argument("--viewport", type=_parse_viewport, default=(1440, 900))
    p_ui.add_argument("--screenshot", type=Path, default=None)
    p_ui.add_argument("--ref", type=Path, default=None)
    p_ui.add_argument("--diff-out", type=Path, default=None)
    p_ui.add_argument("--contract", type=Path, default=None)

    p_sheet = sub.add_parser("sheet", help="Build a labeled side-by-side or before/after contact sheet with optional crop")
    p_sheet.add_argument("images", nargs="+", type=Path)
    p_sheet.add_argument("--out", type=Path, required=True)
    p_sheet.add_argument("--labels", default="", help="Comma-separated labels for each image")
    p_sheet.add_argument("--title", default="Visual Comparison Sheet")
    p_sheet.add_argument("--crop", type=_parse_box, default=None, help="Synchronized crop box x0,y0,x1,y1 (0..1 or px)")
    return ap


def main(argv: list[str] | None = None) -> int:
    ns = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    issues: list[Issue] = []

    if ns.cmd == "spec":
        payload = run_spec(ns.image, colors=ns.colors)
    elif ns.cmd == "diff":
        payload, issues = run_diff(
            ns.ref, ns.cand,
            DiffOpts(out_path=ns.out, threshold=ns.threshold, max_delta_e=ns.max_delta_e,
                     region=ns.region, normal_map=ns.normal_map, contract=ns.contract),
        )
    elif ns.cmd == "mesh":
        payload, issues = run_mesh(
            ns.file, max_tris=ns.max_tris, target_dims=ns.target_dims,
            ref_mesh=ns.ref_mesh, render_sheet=ns.render_sheet, contract=ns.contract,
        )
    elif ns.cmd == "sheet":
        lbls = [s.strip() for s in ns.labels.split(",") if s.strip()]
        payload = run_sheet(ns.images, ns.out, lbls, ns.title, ns.crop)
    else:
        payload, issues = run_ui(ns.target, ns.viewport, screenshot_path=ns.screenshot, ref_path=ns.ref, diff_out=ns.diff_out, contract=ns.contract)

    if ns.as_json:
        print(json.dumps({"metrics": payload, "issues": [asdict(i) for i in issues]}, indent=2))
    else:
        print(json.dumps(payload, indent=2))
        for item in issues:
            print(f"{item.severity.upper():5} [{item.code}] {item.message}")

    return 1 if any(i.severity == "error" for i in issues) else 0


if __name__ == "__main__":
    raise SystemExit(main())
