#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HDR 曝光融合 / 连拍堆栈 / 对焦包围合成。

三种模式都使用成熟、可离线复现的 OpenCV 算法：
- hdr   : 相位相关平移对齐 + Mertens 曝光融合 + 中位曝光去鬼影 + 自动影调
- stack : 平移对齐 + 中位数/sigma-clipped 均值堆栈，降低随机噪点
- focus : 相位相关对齐 + 拉普拉斯焦点权重 + 多频段金字塔融合，输出全景深照片

用法：
  python hdr_stack.py analyze <input.json> <output.json>
  python hdr_stack.py merge   <input.json> <output.json>

merge 输入：
  {"paths":["a.jpg","b.jpg"], "mode":"hdr|stack|focus|auto",
   "align":true, "deghost":true, "deghost_strength":0.35,
   "auto_tone":true, "max_dim":6000, "output":"D:\\out\\result.jpg"}
"""
import json
import math
import os
import re
import statistics
import sys
import tempfile
from collections import Counter

import cv2
import numpy as np
from PIL import Image

from imgio import imread_u, imwrite_u

MAX_DIM = 6000
EXIF_EXPOSURE = 33434
EXIF_FNUMBER = 33437
EXIF_ISO = 34855
EXIF_DATETIME = 36867


def _json_file(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _write_json(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def _mean_luma(img):
    small = cv2.resize(img, (160, 160), interpolation=cv2.INTER_AREA)
    lab = cv2.cvtColor(small, cv2.COLOR_BGR2LAB)
    return float(np.mean(lab[:, :, 0]) / 255.0)


def _sharpness(img):
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    if max(gray.shape) > 900:
        s = 900.0 / max(gray.shape)
        gray = cv2.resize(gray, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


def _exif_info(path):
    info = {"exposure": None, "fnumber": None, "iso": None, "datetime": None}
    try:
        im = Image.open(path)
        exif = im.getexif()
        for tag, key in ((EXIF_EXPOSURE, "exposure"), (EXIF_FNUMBER, "fnumber"),
                         (EXIF_ISO, "iso"), (EXIF_DATETIME, "datetime")):
            v = exif.get(tag)
            if v is None:
                continue
            if key == "exposure":
                try:
                    info[key] = float(v)
                except Exception:
                    pass
            elif key == "fnumber":
                try:
                    info[key] = float(v)
                except Exception:
                    pass
            elif key == "iso":
                try:
                    info[key] = int(v)
                except Exception:
                    pass
            else:
                info[key] = str(v)
    except Exception:
        pass
    return info


def _file_time(path):
    try:
        return os.path.getmtime(path)
    except Exception:
        return 0.0


def _family_name(name):
    """相机连拍/包围曝光通常共享文件名前缀：IMG_0001、DSC_1234、bracket_0。"""
    stem = os.path.splitext(name)[0]
    marker = re.sub(r"(?i)(?:[_\-\s]?(?:hdr|focus|stack|ev|bracket|shot|copy|副本))+$", "", stem)
    marker = re.sub(r"(?i)(?:[_\-\s]?\(?\d+\)?)$", "", marker)
    marker = re.sub(r"(?i)([_\-\s][a-z])$", "", marker)
    return marker.lower()


def _ev_value(exposure):
    if not exposure or exposure <= 0:
        return None
    return math.log2(1.0 / exposure)


def _same_size(a, b):
    if not a or not b:
        return False
    return abs(a[0] - b[0]) <= max(2, a[0] * 0.01) and abs(a[1] - b[1]) <= max(2, a[1] * 0.01)


def inspect_images(paths, max_dim=1200):
    items = []
    for p in paths:
        try:
            img = imread_u(p, cv2.IMREAD_COLOR)
            if img is None:
                continue
            h, w = img.shape[:2]
            scale = min(1.0, float(max_dim) / max(h, w))
            if scale < 1.0:
                img = cv2.resize(img, (max(1, int(w * scale)), max(1, int(h * scale))),
                                 interpolation=cv2.INTER_AREA)
            ex = _exif_info(p)
            ev = _ev_value(ex["exposure"])
            items.append({
                "path": p,
                "name": os.path.basename(p),
                "dir": os.path.dirname(p),
                "family": _family_name(os.path.basename(p)),
                "mtime": _file_time(p),
                "w": w, "h": h,
                "luma": round(_mean_luma(img), 4),
                "sharpness": round(_sharpness(img), 2),
                "exposure": ex["exposure"],
                "ev": round(ev, 2) if ev is not None else None,
                "fnumber": ex["fnumber"],
                "iso": ex["iso"],
                "datetime": ex["datetime"],
            })
        except Exception:
            continue
    return items


def analyze(paths, gap_seconds=90):
    """按目录、分辨率、时间间隔分组，再按曝光差/清晰度差给出建议模式。"""
    items = inspect_images(paths)
    items.sort(key=lambda x: (x["dir"], x["mtime"], x["name"]))
    fam_counts = Counter(x["family"] for x in items)
    use_family = any(v >= 2 for v in fam_counts.values())
    groups = []
    cur = []
    for it in items:
        if not cur:
            cur = [it]
            continue
        prev = cur[-1]
        gap = abs(it["mtime"] - prev["mtime"])
        size_ok = _same_size((it["w"], it["h"]), (prev["w"], prev["h"]))
        family_ok = (not use_family) or it["family"] == prev["family"]
        if it["dir"] == prev["dir"] and size_ok and family_ok and gap <= (gap_seconds if len(cur) < 3 else gap_seconds * 2):
            cur.append(it)
        else:
            groups.append(cur)
            cur = [it]
    if cur:
        groups.append(cur)
    if use_family and all(len(g) < 2 for g in groups):
        groups = []
        cur = []
        for it in items:
            if not cur:
                cur = [it]
                continue
            prev = cur[-1]
            if it["dir"] == prev["dir"] and _same_size((it["w"], it["h"]), (prev["w"], prev["h"])) and abs(it["mtime"] - prev["mtime"]) <= gap_seconds:
                cur.append(it)
            else:
                groups.append(cur)
                cur = [it]
        if cur:
            groups.append(cur)

    out = []
    for idx, g in enumerate(groups):
        if len(g) < 2:
            continue
        lumas = [x["luma"] for x in g]
        sharp = [x["sharpness"] for x in g]
        evs = [x["ev"] for x in g if x["ev"] is not None]
        luma_span = max(lumas) - min(lumas)
        sharp_span = (max(sharp) - min(sharp)) / max(1e-6, max(sharp))
        ev_span = max(evs) - min(evs) if len(evs) >= 2 else 0.0
        if luma_span >= 0.16 or ev_span >= 1.5:
            kind = "hdr"
            confidence = min(0.99, 0.55 + luma_span * 1.4 + min(1.0, ev_span / 4.0) * 0.2)
            reason = ("曝光差异 %.0f%%，EV 跨度 %.1f" % (luma_span * 100, ev_span)) if evs else ("曝光差异 %.0f%%（无 EXIF EV 信息）" % (luma_span * 100))
        elif sharp_span >= 0.12:
            kind = "focus"
            confidence = min(0.99, 0.55 + sharp_span)
            reason = "清晰度差异 %.0f%%，同场景连续拍摄" % (sharp_span * 100)
        elif len(g) >= 3:
            kind = "stack"
            confidence = min(0.95, 0.45 + len(g) / 20.0)
            reason = "同曝光连拍 %d 张，适合降噪堆栈" % len(g)
        else:
            kind = "burst"
            confidence = 0.45
            reason = "同场景连拍，建议手动选择合成模式"
        out.append({
            "id": "g%d" % (idx + 1),
            "kind": kind,
            "suggested_mode": "hdr" if kind == "hdr" else ("focus" if kind == "focus" else "stack"),
            "confidence": round(confidence, 3),
            "reason": reason,
            "count": len(g),
            "paths": [x["path"] for x in g],
            "items": g,
            "meta": {
                "luma_min": round(min(lumas), 3), "luma_max": round(max(lumas), 3),
                "ev_min": round(min(evs), 2) if evs else None,
                "ev_max": round(max(evs), 2) if evs else None,
                "sharp_min": round(min(sharp), 1), "sharp_max": round(max(sharp), 1),
            },
        })
    out.sort(key=lambda x: (-{"hdr": 3, "focus": 2, "stack": 1, "burst": 0}.get(x["kind"], 0), -x["confidence"]))
    return {
        "ok": True,
        "count": len(items),
        "groups": out,
        "note": "自动分组使用 EXIF/时间/亮度/清晰度；可在界面上手动改模式。",
    }


def _load_stack(paths, max_dim=MAX_DIM):
    imgs = []
    for p in paths:
        im = imread_u(p, cv2.IMREAD_COLOR)
        if im is None:
            continue
        h, w = im.shape[:2]
        if max_dim and max(h, w) > max_dim:
            s = float(max_dim) / max(h, w)
            im = cv2.resize(im, (max(1, int(w * s)), max(1, int(h * s))),
                            interpolation=cv2.INTER_AREA)
        imgs.append(im)
    if not imgs:
        raise RuntimeError("没有可读取的图片")
    # 用中位尺寸做统一画布，避免第一张是异常小图导致全部模糊
    ws = sorted(x.shape[1] for x in imgs)
    hs = sorted(x.shape[0] for x in imgs)
    W = int(statistics.median(ws))
    H = int(statistics.median(hs))
    if W < 16 or H < 16:
        raise RuntimeError("图片尺寸过小")
    out = []
    for im in imgs:
        if im.shape[1] != W or im.shape[0] != H:
            im = cv2.resize(im, (W, H), interpolation=cv2.INTER_AREA)
        out.append(im)
    return out


def _align_translation(imgs):
    """相位相关做平移对齐，适合手持 HDR、连拍堆栈和轻微位移的焦点包围。"""
    if len(imgs) < 2:
        return imgs, 0
    ref = cv2.cvtColor(imgs[0], cv2.COLOR_BGR2GRAY)
    ref = cv2.GaussianBlur(ref, (5, 5), 0)
    aligned = [imgs[0]]
    moved = 0
    for im in imgs[1:]:
        g = cv2.cvtColor(im, cv2.COLOR_BGR2GRAY)
        g = cv2.GaussianBlur(g, (5, 5), 0)
        try:
            shift, response = cv2.phaseCorrelate(np.float32(ref), np.float32(g))
            dx, dy = float(shift[0]), float(shift[1])
            if abs(dx) > 1 or abs(dy) > 1:
                # phaseCorrelate 返回的是第二张相对第一张的位移；WARP_INVERSE_MAP 下
                # 使用 +dx/+dy 才能把内容移回参考帧（v2.66 实测修正）。
                M = np.float32([[1, 0, dx], [0, 1, dy]])
                im = cv2.warpAffine(im, M, (im.shape[1], im.shape[0]),
                                    flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
                                    borderMode=cv2.BORDER_REPLICATE)
                moved += 1
        except Exception:
            pass
        aligned.append(im)
    return aligned, moved


def _align_mtb(imgs):
    try:
        align = cv2.createAlignMTB(6, 4, True)
        return align.process(imgs), len(imgs) - 1
    except Exception:
        return _align_translation(imgs)


def _u8_to_float(im):
    return im.astype(np.float32) / 255.0


def _float_to_u8(im):
    return np.clip(im * 255.0 + 0.5, 0, 255).astype(np.uint8)


def _auto_levels(img):
    """按黑白场拉伸并只对欠曝做提亮，避免把本来明亮的场景压灰。"""
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    p1, p50, p99 = np.percentile(gray, [1, 50, 99])
    lo = max(0.0, float(p1) - 1.0)
    hi = min(255.0, float(p99) + 1.0)
    span = max(12.0, hi - lo)
    gain = 255.0 / span
    # 只对偏暗的融合结果补曝光；正常/偏亮场景保持原曝光，避免白底变灰
    if p50 < 72:
        lift = (0.42 * 255.0) / max(1.0, float(p50))
        gain = min(gain, lift, 3.2)
    elif p50 > 196:
        gain = min(gain, 1.06)
    gain = max(0.70, min(3.2, gain))
    if abs(gain - 1.0) < 0.03 and lo < 2 and hi > 253:
        return img
    out = np.clip((img.astype(np.float32) - lo) * gain, 0, 255)
    # 高光柔性压缩，避免天空直接死白
    x = out / 255.0
    hi_mask = x > 0.90
    x[hi_mask] = 0.90 + 0.10 * (1.0 - np.exp(-(x[hi_mask] - 0.90) / 0.10))
    return np.clip(x * 255.0, 0, 255).astype(np.uint8)


def _auto_tone(img, strength=1.0):
    """轻度局部提亮 + 高光保护 + 饱和度回补，避免融合后发灰。"""
    try:
        lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
        l, a, b = cv2.split(lab)
        clip = 1.15 + 0.45 * max(0.0, min(1.0, strength))
        clahe = cv2.createCLAHE(clipLimit=clip, tileGridSize=(8, 8))
        l = clahe.apply(l)
        # 轻微 S 曲线：只压最亮和高光，避免天空过曝
        lut = np.arange(256, dtype=np.float32)
        lut = 255.0 * (lut / 255.0) ** 0.96
        lut = np.clip(lut, 0, 255).astype(np.uint8)
        l = cv2.LUT(l, lut)
        # 中间调 S 曲线，恢复 Mertens 融合后偏灰的反差；两端不动避免死黑/死白
        x = l.astype(np.float32) / 255.0
        s = 0.10 + 0.26 * max(0.0, min(1.0, strength))
        x = np.clip(x + s * (x - 0.5) * 4.0 * x * (1.0 - x), 0, 1)
        l = np.clip(x * 255.0 + 0.5, 0, 255).astype(np.uint8)
        out = cv2.cvtColor(cv2.merge((l, a, b)), cv2.COLOR_LAB2BGR)
        hsv = cv2.cvtColor(out, cv2.COLOR_BGR2HSV).astype(np.float32)
        hsv[:, :, 1] = np.clip(hsv[:, :, 1] * 1.035, 0, 255)
        return cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2BGR)
    except Exception:
        return img


def _sigma_clip_mean(arr, sigma=2.5):
    """对一组 uint8/float 帧做 sigma-clipped 均值，去掉热噪点/飞虫/瞬时高光。"""
    med = np.median(arr, axis=0)
    mad = np.median(np.abs(arr - med), axis=0)
    scale = 1.4826 * mad
    scale = np.maximum(scale, 2.0)
    keep = np.abs(arr - med) <= sigma * scale
    # 每一帧至少保留中心值；用 weighted mean 避免除零
    w = keep.astype(np.float32)
    wsum = np.maximum(w.sum(axis=0), 1.0)
    return (arr * w).sum(axis=0) / wsum


def _focus_maps(imgs):
    maps = []
    for im in imgs:
        gray = cv2.cvtColor(im, cv2.COLOR_BGR2GRAY)
        lap = np.abs(cv2.Laplacian(gray, cv2.CV_32F))
        # 局部窗口聚合，避免单像素噪声决定焦点
        sigma = max(1.0, min(gray.shape) / 260.0)
        w = cv2.GaussianBlur(lap, (0, 0), sigma)
        # 限制极端值，让平滑区域也有极小基础权重
        hi = float(np.percentile(w, 99.5)) or 1.0
        w = np.clip(w / hi, 0.0, 1.0)
        w = w ** 0.85 + 0.004
        maps.append(w.astype(np.float32))
    return maps


def _pyramid_focus_blend(imgs, maps, max_levels=6):
    """多频段拉普拉斯金字塔融合：焦点权重在低频/高频分别混合，缝更少。"""
    h, w = imgs[0].shape[:2]
    levels = max(1, min(max_levels, int(math.log2(max(2, min(h, w)))) - 3))
    # 每层权重归一化，保证重建不偏色
    gauss_imgs = []
    gauss_weights = []
    for im, m in zip(imgs, maps):
        gi = [im.astype(np.float32)]
        gw = [m.astype(np.float32)]
        for _ in range(levels - 1):
            gi.append(cv2.pyrDown(gi[-1]))
            gw.append(cv2.pyrDown(gw[-1]))
        gauss_imgs.append(gi)
        gauss_weights.append(gw)

    for level in range(levels):
        s = np.zeros_like(gauss_weights[0][level], dtype=np.float32)
        for i in range(len(imgs)):
            s += gauss_weights[i][level]
        s = np.maximum(s, 1e-6)
        for i in range(len(imgs)):
            gauss_weights[i][level] /= s

    # 顶部低频层直接加权
    top = np.zeros_like(gauss_imgs[0][-1], dtype=np.float32)
    for i in range(len(imgs)):
        top += gauss_imgs[i][-1] * gauss_weights[i][-1][:, :, None]

    out = top
    for level in range(levels - 2, -1, -1):
        target_h, target_w = gauss_imgs[0][level].shape[:2]
        blend_lap = np.zeros_like(gauss_imgs[0][level], dtype=np.float32)
        for i in range(len(imgs)):
            lap = gauss_imgs[i][level] - cv2.pyrUp(gauss_imgs[i][level + 1], dstsize=(target_w, target_h))
            blend_lap += lap * gauss_weights[i][level][:, :, None]
        out = cv2.pyrUp(out, dstsize=(target_w, target_h)) + blend_lap
    return np.clip(out, 0, 255).astype(np.uint8)


def merge_hdr(imgs, do_align=True, deghost=True, deghost_strength=0.35, auto_tone=True):
    if len(imgs) < 2:
        raise RuntimeError("HDR 合成至少需要 2 张")
    if do_align:
        imgs, moved = _align_translation(imgs)
    else:
        moved = 0
    f = [_u8_to_float(x) for x in imgs]
    try:
        mertens = cv2.createMergeMertens(1.0, 1.0, 0.0)
    except TypeError:
        mertens = cv2.createMergeMertens()
    fused = mertens.process(f)
    fused = np.clip(fused, 0.0, 1.0)
    method = "phase+Mertens"
    # OpenCV 5.0.0 的 MergeMertens 在部分构建里返回 0–1/255 范围的浮点结果，
    # 直接乘 255 就接近全黑。先按最大值做一次量纲修正，再做退化判断。
    if 1e-6 < float(fused.max()) < 0.05:
        fused = np.clip(fused * 255.0, 0.0, 1.0)
        method = "phase+Mertens(scale-fix)"
    # 同一曝光/几乎无曝光差的输入会让 Mertens 权重退化，输出接近全黑；
    # 这时退回对齐后的均值，避免用户误选同亮度照片时得到黑图。
    if float(fused.mean()) < 0.01 or float(fused.max()) < 0.05:
        fused = np.mean(np.stack(f, axis=0), axis=0)
        method = "mean-fallback"
    if deghost and len(f) >= 3 and method != "mean-fallback":
        # 先把每张按全局亮度归一化，再和中位帧做逐像素差；静止场景的曝光差
        # 会被归一化抵消，只有运动物体/飞虫/飘叶等局部差异会留下明显残差。
        means = [max(1e-4, float(x.mean())) for x in f]
        target = float(np.median(means))
        norm = [np.clip(x * (target / m), 0.0, 1.0) for x, m in zip(f, means)]
        med = np.median(np.stack(norm, axis=0), axis=0)
        diff = np.mean(np.abs(np.stack(norm, axis=0) - med), axis=(0, 3))
        mask = np.clip((diff - 0.055) / 0.08, 0, 1)
        mask = cv2.GaussianBlur(mask, (0, 0), 2.0)[:, :, None] * float(deghost_strength)
        lumas = [float(x.mean()) for x in f]
        mid = int(np.argmin([abs(x - np.median(lumas)) for x in lumas]))
        fused = fused * (1.0 - mask) + f[mid] * mask
    out = _float_to_u8(fused)
    out = _auto_levels(out)
    if auto_tone:
        out = _auto_tone(out, 0.85)
    return out, {"aligned": moved, "deghost": bool(deghost and len(imgs) >= 3 and method != "mean-fallback"), "method": method}


def merge_focus(imgs, do_align=False, auto_tone=False):
    if len(imgs) < 2:
        raise RuntimeError("对焦包围合成至少需要 2 张")
    if do_align:
        imgs, moved = _align_translation(imgs)
    else:
        moved = 0
    maps = _focus_maps(imgs)
    out = _pyramid_focus_blend(imgs, maps)
    if auto_tone:
        out = _auto_tone(out, 0.65)
    return out, {"aligned": moved, "method": "laplacian-pyramid-focus"}


def merge_stack(imgs, do_align=True, auto_tone=True):
    if len(imgs) < 2:
        raise RuntimeError("堆栈至少需要 2 张")
    if do_align:
        imgs, moved = _align_translation(imgs)
    else:
        moved = 0
    arr = np.stack(imgs, axis=0).astype(np.float32)
    if len(imgs) >= 5:
        out = _sigma_clip_mean(arr)
        method = "sigma-clipped-mean"
    elif len(imgs) >= 3:
        out = np.median(arr, axis=0)
        method = "median"
    else:
        out = np.mean(arr, axis=0)
        method = "mean"
    out = np.clip(out, 0, 255).astype(np.uint8)
    if auto_tone:
        out = _auto_tone(out, 0.7)
    return out, {"aligned": moved, "method": method}


def _mode_from_paths(paths, requested):
    if requested and requested != "auto":
        return requested
    a = analyze(paths)
    if not a["groups"]:
        return "hdr" if len(paths) >= 2 else "single"
    return a["groups"][0]["suggested_mode"]


def do_merge(cfg):
    paths = cfg.get("paths") or []
    if isinstance(paths, str):
        paths = [paths]
    if len(paths) < 1:
        raise RuntimeError("没有输入图片")
    mode = _mode_from_paths(paths, (cfg.get("mode") or "auto").lower())
    if mode == "noise":
        mode = "stack"
    max_dim = int(cfg.get("max_dim") or MAX_DIM)
    imgs = _load_stack(paths, max_dim)
    auto_tone = bool(cfg.get("auto_tone", True))
    if mode == "focus":
        out, meta = merge_focus(imgs, bool(cfg.get("align")), auto_tone)
    elif mode == "stack":
        out, meta = merge_stack(imgs, cfg.get("align", True) is not False, auto_tone)
    elif mode == "hdr":
        out, meta = merge_hdr(imgs, cfg.get("align", True) is not False,
                              cfg.get("deghost", True) is not False,
                              float(cfg.get("deghost_strength", 0.35)),
                              auto_tone)
    else:
        out = imgs[0]
        meta = {"method": "single"}
    return out, mode, meta


def main():
    if len(sys.argv) < 4:
        print(json.dumps({"ok": False, "error": "usage: hdr_stack.py analyze|merge input output"}))
        return 2
    cmd, inp, out = sys.argv[1].lower(), sys.argv[2], sys.argv[3]
    json_out = out
    try:
        if cmd == "analyze":
            cfg = _json_file(inp)
            result = analyze(cfg.get("paths") or [], int(cfg.get("gap", 90)))
            if "output_json" in cfg:
                out = cfg["output_json"]
            _write_json(out, result)
            print(json.dumps({"ok": True, "groups": len(result["groups"]), "count": result["count"]}, ensure_ascii=False))
            return 0
        if cmd == "merge":
            cfg = _json_file(inp)
            json_out = out
            img, mode, meta = do_merge(cfg)
            out = cfg.get("output") or out
            if os.path.abspath(json_out) == os.path.abspath(out):
                json_out = out + ".result.json"
            out_dir = os.path.dirname(out)
            if out_dir:
                os.makedirs(out_dir, exist_ok=True)
            ok = imwrite_u(out, img, [cv2.IMWRITE_JPEG_QUALITY, 96] if out.lower().endswith((".jpg", ".jpeg")) else None)
            if not ok:
                raise RuntimeError("写入失败")
            result = {
                "ok": True, "output": out, "mode": mode,
                "w": int(img.shape[1]), "h": int(img.shape[0]),
                "meta": meta,
            }
            _write_json(json_out, result)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        print(json.dumps({"ok": False, "error": "unknown command"}, ensure_ascii=False))
        return 2
    except Exception as e:
        import traceback
        err_json = {"ok": False, "error": str(e), "tb": traceback.format_exc()[-800:]}
        try:
            _write_json(json_out, err_json)
        except Exception:
            pass
        print(json.dumps(err_json, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
