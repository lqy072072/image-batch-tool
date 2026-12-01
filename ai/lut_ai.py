#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AI LUT 工作台（质量优先，本地离线）。

三个入口：
  reference : 当前图 + 参考图 -> 3 个强度的 3D LUT
  auto      : 当前图 -> 场景识别 -> 3 个风格方向的 3D LUT
  text      : 当前图 + 文字/随机 -> 3 个风格 LUT；可选本地 FLUX 生成调色目标

核心不是“把照片像素直接当 LUT”，而是：
  1. 用场景/人脸/直方图做风格规划；
  2. 生成一个保留结构的“调色目标”；
  3. 用正则化多项式拟合 33³ LUT；
  4. 自动质检（ΔE、肤色、高光/暗部、色偏）后给 3 个候选。

输出标准 .cube，现有 C# LUT 引擎可直接套用。
"""
import base64
import itertools
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time

import cv2
import numpy as np

BASE = os.path.dirname(os.path.abspath(__file__))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from imgio import imread_u, imwrite_u  # noqa: E402

SIZE = 33
MODEL_DIR = os.path.join(BASE, "models")
SCENE_MODEL = os.path.join(MODEL_DIR, "model.onnx")
FACE_MODEL = os.path.join(MODEL_DIR, "face_detection_yunet.onnx")

SCENE_GROUPS = {
    "portrait": set(range(0, 20)) | set(range(832, 846)) | set(range(281, 287)) | set(range(779, 791)),
    "landscape": set(range(948, 960)) | set(range(970, 980)) | set(range(30, 40)),
    "food": set(range(920, 940)),
    "architecture": set(range(480, 510)),
}


# ---------------------------------------------------------------------------
# 基础图像
# ---------------------------------------------------------------------------
def load_rgb(path, max_edge=1400):
    img = imread_u(path, cv2.IMREAD_COLOR)
    if img is None:
        return None
    if max(img.shape[:2]) > max_edge:
        s = max_edge / float(max(img.shape[:2]))
        img = cv2.resize(img, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
    return cv2.cvtColor(img, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0


def clip01(x):
    return np.clip(x, 0.0, 1.0).astype(np.float32)


def luma(rgb):
    return 0.299 * rgb[..., 0] + 0.587 * rgb[..., 1] + 0.114 * rgb[..., 2]


def rgb2lab(rgb):
    # OpenCV float32 RGB 0..1 -> Lab（L 0..100）
    return cv2.cvtColor(clip01(rgb), cv2.COLOR_RGB2LAB)


def lab2rgb(lab):
    return clip01(cv2.cvtColor(lab.astype(np.float32), cv2.COLOR_LAB2RGB))


def image_stats(rgb):
    l = luma(rgb)
    p = np.percentile(l, [1, 5, 50, 95, 99])
    mx = rgb.max(axis=2)
    mn = rgb.min(axis=2)
    sat = np.where(mx > 1e-5, (mx - mn) / np.maximum(mx, 1e-5), 0.0)
    return {
        "mean": round(float(l.mean()), 4),
        "median": round(float(p[2]), 4),
        "p1": round(float(p[0]), 4),
        "p5": round(float(p[1]), 4),
        "p95": round(float(p[3]), 4),
        "p99": round(float(p[4]), 4),
        "contrast": round(float(p[3] - p[1]), 4),
        "saturation": round(float(sat.mean()), 4),
        "warmth": round(float(rgb[..., 0].mean() - rgb[..., 2].mean()), 4),
        "clip_high": round(float((l > 0.985).mean()), 4),
        "clip_low": round(float((l < 0.015).mean()), 4),
    }


# ---------------------------------------------------------------------------
# 场景识别 / 人脸保护
# ---------------------------------------------------------------------------
_SCENE_SESS = None


def _scene_session():
    global _SCENE_SESS
    if _SCENE_SESS is not None:
        return _SCENE_SESS
    if not os.path.isfile(SCENE_MODEL):
        return None
    try:
        import onnxruntime as ort
        _SCENE_SESS = ort.InferenceSession(SCENE_MODEL, providers=["CPUExecutionProvider"])
    except Exception:
        _SCENE_SESS = False
    return _SCENE_SESS


def scene_scores(rgb):
    sess = _scene_session()
    if not sess:
        return {}, "generic"
    try:
        small = cv2.resize(rgb, (224, 224), interpolation=cv2.INTER_AREA)
        x = (small - np.array([0.485, 0.456, 0.406], np.float32)) / np.array([0.229, 0.224, 0.225], np.float32)
        x = np.ascontiguousarray(x.transpose(2, 0, 1)[None, ...].astype(np.float32))
        out = sess.run(None, {sess.get_inputs()[0].name: x})[0][0]
        probs = np.asarray(out, np.float32).reshape(-1)
        # 该 ImageNet 模型输出是 logits；先做 softmax，不能直接当概率累加。
        if probs.size and (probs.min() < 0.0 or float(probs.sum()) > 1.5):
            probs = probs - float(probs.max())
            probs = np.exp(probs)
            probs = probs / max(1e-9, float(probs.sum()))
        scores = {}
        for name, classes in SCENE_GROUPS.items():
            scores[name] = float(sum(float(probs[c]) for c in classes if c < len(probs)))
        scene = max(scores, key=scores.get)
        if scores[scene] < 0.08:
            scene = "generic"
        return {k: round(v, 4) for k, v in scores.items()}, scene
    except Exception:
        return {}, "generic"


_FACE_DET = None


def face_boxes(rgb):
    global _FACE_DET
    if not os.path.isfile(FACE_MODEL):
        return []
    try:
        h, w = rgb.shape[:2]
        scale = min(1.0, 1280.0 / max(h, w))
        sw, sh = max(1, int(w * scale)), max(1, int(h * scale))
        bgr = cv2.cvtColor((rgb * 255).clip(0, 255).astype(np.uint8), cv2.COLOR_RGB2BGR)
        if scale < 1.0:
            bgr = cv2.resize(bgr, (sw, sh), interpolation=cv2.INTER_AREA)
        if _FACE_DET is None:
            _FACE_DET = cv2.FaceDetectorYN_create(FACE_MODEL, "", (sw, sh), 0.6, 0.3, 5000)
        else:
            _FACE_DET.setInputSize((sw, sh))
        _, faces = _FACE_DET.detect(bgr)
        boxes = []
        if faces is not None:
            for f in faces:
                x, y, fw, fh = [float(v) for v in f[:4]]
                boxes.append([x / sw, y / sh, fw / sw, fh / sh])
        return boxes
    except Exception:
        return []


def skin_mask(rgb, boxes=None, feather=0.008):
    """YCbCr 肤色 + 人脸框约束；返回 0..1 软遮罩。"""
    u8 = (rgb * 255).clip(0, 255).astype(np.uint8)
    ycc = cv2.cvtColor(u8, cv2.COLOR_RGB2YCrCb)
    cr = ycc[..., 1]
    cb = ycc[..., 2]
    m = ((cr >= 132) & (cr <= 180) & (cb >= 76) & (cb <= 132)).astype(np.float32)
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    m = cv2.GaussianBlur(m, (0, 0), max(1.0, min(rgb.shape[:2]) * feather))
    if boxes:
        face = np.zeros_like(m)
        h, w = m.shape
        for x, y, fw, fh in boxes:
            x0 = max(0, int((x - fw * 0.15) * w))
            x1 = min(w, int((x + fw * 1.15) * w))
            y0 = max(0, int((y - fh * 0.10) * h))
            y1 = min(h, int((y + fh * 1.10) * h))
            face[y0:y1, x0:x1] = 1.0
        face = cv2.GaussianBlur(face, (0, 0), max(1.0, min(rgb.shape[:2]) * 0.018))
        m = np.maximum(m * 0.65, face * 0.85)
    return np.clip(m, 0, 1)


def analyze_image(rgb):
    scores, scene = scene_scores(rgb)
    boxes = face_boxes(rgb)
    if boxes and sum(max(0.0, b[2]) * max(0.0, b[3]) for b in boxes) > 0.018:
        scene = "portrait"
    st = image_stats(rgb)
    if st["median"] < 0.24:
        tone = "low"
    elif st["median"] > 0.72:
        tone = "high"
    else:
        tone = "normal"
    return {
        "scene": scene,
        "scene_scores": scores,
        "stats": st,
        "tone": tone,
        "faces": len(boxes),
        "suggestions": suggest_styles(scene, st, tone),
    }


# ---------------------------------------------------------------------------
# 风格配方 / 调色目标
# ---------------------------------------------------------------------------
STYLES = {
    "自然通透": dict(exposure=1.025, contrast=1.04, saturation=1.04, warmth=0.008, tint=0.0,
                  shadows=0.018, highlights=-0.020, gamma=1.0, fade=0.0,
                  sh=(0.0, 0.0, 0.0), hi=(0.004, 0.002, -0.002)),
    "暖调胶片": dict(exposure=1.005, contrast=1.06, saturation=0.94, warmth=0.035, tint=0.006,
                  shadows=0.032, highlights=-0.035, gamma=0.985, fade=0.055,
                  sh=(0.020, 0.010, -0.010), hi=(0.028, 0.014, -0.018)),
    "青橙电影": dict(exposure=0.995, contrast=1.16, saturation=0.96, warmth=0.012, tint=-0.004,
                  shadows=0.010, highlights=-0.045, gamma=0.96, fade=0.02,
                  sh=(-0.010, 0.012, 0.022), hi=(0.032, 0.012, -0.026)),
    "低饱和日系": dict(exposure=1.035, contrast=0.94, saturation=0.80, warmth=-0.004, tint=0.006,
                   shadows=0.045, highlights=-0.018, gamma=1.02, fade=0.075,
                   sh=(0.008, 0.008, 0.012), hi=(0.004, 0.006, 0.010)),
    "冷调赛博": dict(exposure=0.985, contrast=1.18, saturation=1.02, warmth=-0.030, tint=-0.008,
                  shadows=0.004, highlights=-0.052, gamma=0.94, fade=0.015,
                  sh=(-0.012, 0.004, 0.034), hi=(0.008, 0.018, 0.038)),
    "高对比黑白": dict(exposure=1.0, contrast=1.22, saturation=0.0, warmth=0.0, tint=0.0,
                   shadows=-0.008, highlights=-0.035, gamma=0.95, fade=0.0,
                   sh=(0.0, 0.0, 0.0), hi=(0.0, 0.0, 0.0)),
    "暖食亮调": dict(exposure=1.045, contrast=1.05, saturation=1.10, warmth=0.026, tint=0.004,
                  shadows=0.012, highlights=-0.022, gamma=1.0, fade=0.0,
                  sh=(0.012, 0.006, -0.004), hi=(0.020, 0.010, -0.010)),
    "冷调建筑": dict(exposure=1.0, contrast=1.12, saturation=0.92, warmth=-0.020, tint=0.0,
                  shadows=0.006, highlights=-0.040, gamma=0.97, fade=0.01,
                  sh=(-0.008, 0.004, 0.018), hi=(0.006, 0.010, 0.022)),
}


def suggest_styles(scene, st, tone):
    if scene == "portrait":
        pool = ["自然通透", "暖调胶片", "低饱和日系", "青橙电影"]
    elif scene == "landscape":
        pool = ["自然通透", "青橙电影", "低饱和日系", "暖调胶片"]
    elif scene == "food":
        pool = ["暖食亮调", "暖调胶片", "自然通透", "低饱和日系"]
    elif scene == "architecture":
        pool = ["冷调建筑", "青橙电影", "高对比黑白", "自然通透"]
    else:
        pool = ["自然通透", "暖调胶片", "青橙电影", "低饱和日系"]
    if tone == "low":
        pool = ["青橙电影", "冷调赛博", "暖调胶片"] + [x for x in pool if x not in ("高对比黑白",)]
    elif tone == "high":
        pool = ["自然通透", "低饱和日系", "暖调胶片", "青橙电影"]
    return pool[:3]


PROMPT_RULES = [
    (("黑白", "mono", "b&w"), ["高对比黑白", "自然通透", "低饱和日系"]),
    (("青橙", "电影", "cinematic", "teal"), ["青橙电影", "冷调赛博", "暖调胶片"]),
    (("暖", "胶片", "复古", "film", "vintage"), ["暖调胶片", "自然通透", "低饱和日系"]),
    (("冷", "蓝", "赛博", "cyber", "blue"), ["冷调赛博", "冷调建筑", "青橙电影"]),
    (("低饱和", "日系", "清新", "淡", "pastel"), ["低饱和日系", "自然通透", "暖调胶片"]),
    (("食", "暖食", "food"), ["暖食亮调", "暖调胶片", "自然通透"]),
]


def styles_from_prompt(prompt, scene, st, tone):
    p = (prompt or "").lower()
    for keys, names in PROMPT_RULES:
        if any(k.lower() in p for k in keys):
            return names
    return suggest_styles(scene, st, tone)


def apply_style(rgb, p):
    x = rgb.astype(np.float32).copy()
    warm = float(p.get("warmth", 0.0))
    tint = float(p.get("tint", 0.0))
    x[..., 0] *= (1.0 + warm)
    x[..., 2] *= (1.0 - warm)
    x[..., 1] *= (1.0 + tint)
    x *= float(p.get("exposure", 1.0))
    x = (x - 0.5) * float(p.get("contrast", 1.0)) + 0.5
    l = luma(x)[..., None]
    x = x + float(p.get("shadows", 0.0)) * np.power(1.0 - l, 2.0)
    x = x + float(p.get("highlights", 0.0)) * np.power(l, 2.0)
    l = luma(x)[..., None]
    sat = float(p.get("saturation", 1.0))
    x = l + (x - l) * sat
    sh = np.array(p.get("sh", (0, 0, 0)), np.float32)
    hi = np.array(p.get("hi", (0, 0, 0)), np.float32)
    l = luma(x)[..., None]
    x = x + sh * np.power(1.0 - l, 2.0) + hi * np.power(l, 2.0)
    fade = float(p.get("fade", 0.0))
    if fade > 0:
        x = x * (1.0 - fade * 0.5) + fade * 0.035
    x = np.power(np.clip(x, 0, 1), float(p.get("gamma", 1.0)))
    return clip01(x)


def quantile_match(src_ch, ref_ch, bins=256):
    q = np.linspace(0.0, 1.0, bins)
    s = np.quantile(src_ch.reshape(-1), q)
    r = np.quantile(ref_ch.reshape(-1), q)
    return np.interp(src_ch, s, r).astype(np.float32)


def palette_target(src, ref, strength=0.78, boxes=None):
    """把参考图的色彩/影调转移到当前图，保留当前图结构。

    参考图只贡献 Lab 统计和 CDF，不直接复制参考图像素，避免“换了一张图”。
    """
    sl = rgb2lab(src)
    rl = rgb2lab(ref)
    out = sl.copy()

    # L：分位匹配保留参考影调，再与当前图 L 混合；a/b：均值/方差迁移更稳。
    l_match = quantile_match(sl[..., 0], rl[..., 0])
    out[..., 0] = (0.62 * l_match + 0.38 * sl[..., 0]) * strength + sl[..., 0] * (1.0 - strength)
    for c in (1, 2):
        sm, ss = float(sl[..., c].mean()), max(1e-3, float(sl[..., c].std()))
        rm, rs = float(rl[..., c].mean()), max(1e-3, float(rl[..., c].std()))
        moved = (sl[..., c] - sm) / ss * rs + rm
        out[..., c] = moved * strength + sl[..., c] * (1.0 - strength)

    target = lab2rgb(out)
    # 肤色保护：参考图的偏色不直接压到脸上。
    skin = skin_mask(src, boxes)
    if float(skin.mean()) > 0.002:
        keep = 0.42 + 0.58 * (1.0 - skin[:, :, None])
        target = src * (1.0 - keep) + target * keep
    # 高光/暗部保护：避免把白底、灯泡、黑发拉成色块。
    l = luma(src)[..., None]
    protect = np.clip((l - 0.88) / 0.12, 0, 1) + np.clip((0.10 - l) / 0.10, 0, 1)
    target = target * (1.0 - protect * 0.55) + src * (protect * 0.55)
    return clip01(target)


# ---------------------------------------------------------------------------
# 3D LUT 拟合
# ---------------------------------------------------------------------------
def poly_features(rgb, degree=4):
    """u=2x-1 的完全多项式特征；degree=4 时 35 项。"""
    u = (rgb.astype(np.float64) * 2.0 - 1.0)
    cols = [np.ones((u.shape[0], 1), np.float64)]
    names = [u[:, 0], u[:, 1], u[:, 2]]
    cols.extend([n[:, None] for n in names])
    for d in range(2, degree + 1):
        for comb in itertools.combinations_with_replacement(range(3), d):
            v = np.ones(u.shape[0], np.float64)
            for idx in comb:
                v *= u[:, idx]
            cols.append(v[:, None])
    return np.concatenate(cols, axis=1)


def fit_lut(src, target, strength=0.9, size=SIZE, degree=4, ridge=2e-3, sample=120000, seed=17):
    """从源图/目标图拟合平滑 3D LUT。返回 (table, metrics_payload)。"""
    h, w = src.shape[:2]
    xs = src.reshape(-1, 3)
    ys = target.reshape(-1, 3)
    n = xs.shape[0]
    if n > sample:
        # 便携版 numpy 没有 numpy.random；用等距采样，稳定且可复现。
        idx = np.linspace(0, n - 1, sample).astype(np.int64)
        xs, ys = xs[idx], ys[idx]
    # 低权重恒等网格，抑制极端色外推；不是主约束，主约束仍是目标像素。
    axis = np.linspace(0, 1, 9, dtype=np.float32)
    b, g, r = np.meshgrid(axis, axis, axis, indexing="ij")
    ident = np.stack([r, g, b], axis=-1).reshape(-1, 3)
    xs = np.concatenate([xs, ident], axis=0)
    ys = np.concatenate([ys, ident], axis=0)
    wgt = np.ones(xs.shape[0], np.float64)
    wgt[len(wgt) - ident.shape[0]:] = 0.025

    X = poly_features(xs, degree)
    # 两遍 IRLS，压住少量失配像素（运动、边缘、参考图没有的颜色）
    w = wgt.copy()
    out_w = None
    for it in range(2):
        A = X.T @ (X * w[:, None]) + ridge * np.eye(X.shape[1], dtype=np.float64)
        B = X.T @ (ys * w[:, None])
        try:
            coef = np.linalg.solve(A, B)
        except Exception:
            coef = np.linalg.lstsq(X, ys, rcond=None)[0]
        pred = X @ coef
        resid = np.sqrt(np.mean((pred - ys) ** 2, axis=1))
        w = wgt / (1.0 + np.square(resid / 0.10))
        out_w = resid

    # 33³ 网格
    ax = np.linspace(0, 1, size, dtype=np.float32)
    bb, gg, rr = np.meshgrid(ax, ax, ax, indexing="ij")
    grid = np.stack([rr, gg, bb], axis=-1).reshape(-1, 3)
    table = (poly_features(grid, degree) @ coef).reshape(size, size, size, 3)
    table = np.clip(table, 0, 1).astype(np.float32)
    ident_table = np.stack([rr, gg, bb], axis=-1).reshape(size, size, size, 3).astype(np.float32)
    table = table * float(strength) + ident_table * (1.0 - float(strength))
    table = np.clip(table, 0, 1).astype(np.float32)
    return table, {
        "fit_rmse": round(float(np.sqrt(np.mean(out_w ** 2))), 5),
        "pixels": int(xs.shape[0] - ident.shape[0]),
        "degree": degree,
        "strength": round(float(strength), 3),
    }


def save_cube(path, table, title):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    lines = ['TITLE "%s"' % str(title).replace('"', "'"), "LUT_3D_SIZE %d" % table.shape[0],
             "DOMAIN_MIN 0 0 0", "DOMAIN_MAX 1 1 1", ""]
    for b in range(table.shape[0]):
        for g in range(table.shape[1]):
            for r in range(table.shape[2]):
                v = table[b, g, r]
                lines.append("%.6f %.6f %.6f" % (float(v[0]), float(v[1]), float(v[2])))
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")


def apply_lut(rgb, table):
    size = table.shape[0]
    h, w = rgb.shape[:2]
    coords = np.clip(rgb.reshape(-1, 3), 0, 1) * (size - 1)
    i0 = np.floor(coords).astype(np.int32)
    i1 = np.minimum(i0 + 1, size - 1)
    f = (coords - i0).astype(np.float32)
    flat = table.reshape(-1, 3).astype(np.float32)

    def at(bi, gi, ri):
        return flat[(bi * size + gi) * size + ri]

    r0, g0, b0 = i0[:, 0], i0[:, 1], i0[:, 2]
    r1, g1, b1 = i1[:, 0], i1[:, 1], i1[:, 2]
    fr, fg, fb = f[:, 0:1], f[:, 1:2], f[:, 2:3]
    c000 = at(b0, g0, r0)
    c001 = at(b0, g0, r1)
    c010 = at(b0, g1, r0)
    c011 = at(b0, g1, r1)
    c100 = at(b1, g0, r0)
    c101 = at(b1, g0, r1)
    c110 = at(b1, g1, r0)
    c111 = at(b1, g1, r1)
    c00 = c000 * (1 - fr) + c001 * fr
    c01 = c010 * (1 - fr) + c011 * fr
    c10 = c100 * (1 - fr) + c101 * fr
    c11 = c110 * (1 - fr) + c111 * fr
    c0 = c00 * (1 - fg) + c01 * fg
    c1 = c10 * (1 - fg) + c11 * fg
    out = c0 * (1 - fb) + c1 * fb
    return np.clip(out.reshape(h, w, 3), 0, 1).astype(np.float32)


def preview_data_url(rgb, table, max_side=900, quality=86):
    h, w = rgb.shape[:2]
    scale = min(1.0, max_side / float(max(h, w)))
    small = cv2.resize(rgb, (max(1, int(w * scale)), max(1, int(h * scale))), interpolation=cv2.INTER_AREA) if scale < 1 else rgb
    out = apply_lut(small, table)
    bgr = cv2.cvtColor((out * 255).clip(0, 255).astype(np.uint8), cv2.COLOR_RGB2BGR)
    ok, buf = cv2.imencode(".jpg", bgr, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
    if not ok:
        return ""
    return "data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode("ascii")


def quality_metrics(src, target, table, boxes=None, max_side=720):
    h, w = src.shape[:2]
    scale = min(1.0, max_side / float(max(h, w)))
    if scale < 1:
        s = cv2.resize(src, (max(1, int(w * scale)), max(1, int(h * scale))), interpolation=cv2.INTER_AREA)
        t = cv2.resize(target, (max(1, int(w * scale)), max(1, int(h * scale))), interpolation=cv2.INTER_AREA)
    else:
        s, t = src, target
    out = apply_lut(s, table)
    sl, tl, ol = rgb2lab(s), rgb2lab(t), rgb2lab(out)
    de = float(np.mean(np.linalg.norm(ol - tl, axis=2)))
    # 结果自身的可用性惩罚
    l = luma(out)
    clip_hi = float((l > 0.985).mean())
    clip_low = float((l < 0.015).mean())
    sat = float(((out.max(2) - out.min(2)) / np.maximum(out.max(2), 1e-5)).mean())
    skin = skin_mask(s, boxes)
    skin_shift = 0.0
    if float(skin.mean()) > 0.002:
        sm = skin[:, :, None]
        diff = np.abs(rgb2lab(out)[..., 1:] - rgb2lab(s)[..., 1:]) * sm
        skin_shift = float(diff.sum() / (sm.sum() * 2.0 + 1e-6))
    score = 100.0 - de * 5.0 - clip_hi * 90.0 - clip_low * 55.0
    score -= max(0.0, skin_shift - 4.0) * 1.6
    score = max(0.0, min(100.0, score))
    return {
        "score": round(score, 1),
        "delta_e": round(de, 2),
        "clip_high": round(clip_hi, 4),
        "clip_low": round(clip_low, 4),
        "saturation": round(sat, 4),
        "skin_shift": round(skin_shift, 2),
    }


# ---------------------------------------------------------------------------
# 可选：本地 FLUX 生成“调色目标”
# ---------------------------------------------------------------------------
def flux_target(src_path, prompt, tmp_dir, seed=0):
    gen = os.path.join(BASE, "gen_edit.py")
    if not os.path.isfile(gen):
        return None, "缺少 gen_edit.py"
    # 4B FLUX + Qwen3 文本编码器在 6GB 卡上会在权重准备阶段失败；
    # 先做轻量显存预检，直接回退，避免用户白等一分钟。
    try:
        q = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
            stderr=subprocess.DEVNULL, timeout=5, text=True, encoding="utf-8", errors="replace")
        total_mb = max([int(x.strip()) for x in q.splitlines() if x.strip().isdigit()] or [0])
        if 0 < total_mb < 7000:
            return None, ("当前显卡显存约 %.1fGB，4B FLUX 目标需要更大显存，已跳过" % (total_mb / 1024.0))
    except Exception:
        pass
    out = os.path.join(tmp_dir, "flux_target_%d.png" % int(time.time() * 1000))
    cfg_path = os.path.join(tmp_dir, "flux_cfg_%d.json" % int(time.time() * 1000))
    res_path = os.path.join(tmp_dir, "flux_res_%d.json" % int(time.time() * 1000))
    cfg = {
        "input": src_path,
        "output": out,
        "prompt": ("Only change the overall color grading, tone curve and color palette. "
                   "Preserve composition, objects, faces, identity, detail and framing exactly. "
                   "Do not add or remove objects, do not retouch skin, do not change geometry. "
                   "Target look: " + (prompt or "natural cinematic color grade")),
        "mode": "edit", "task": "edit", "strength": 0.50, "steps": 4,
        "max_side": 1024, "seed": int(seed) if seed else -1,
        "negative": "changed composition, moved subject, extra objects, text, watermark, oversaturated, color banding, plastic skin",
        "protect_face": True, "timeout_sec": 1200,
        # 6GB 卡：gen_edit.py 会据此转成 --max-vram 5.2，避免权重准备阶段直接 OOM。
        "vram_gb": 6.0,
    }
    try:
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False)
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        p = subprocess.run([sys.executable, gen, "run", cfg_path, res_path], cwd=BASE,
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           env=env, timeout=1250, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        rj = {}
        try:
            if os.path.isfile(res_path):
                with open(res_path, "r", encoding="utf-8") as f:
                    rj = json.load(f)
        except Exception:
            rj = {}
        if not os.path.isfile(out) or os.path.getsize(out) < 1000:
            detail = (rj.get("error") or rj.get("code") or (p.stderr or p.stdout or "").strip()[-500:])
            return None, ("FLUX 目标生成失败：" + (detail or "sd-cli 未产出图片"))
        return out, ""
    except Exception as ex:
        return None, "FLUX 目标生成异常：" + str(ex)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def safe_name(s, default="AI"):
    s = re.sub(r'[\\/:*?"<>|]+', "_", str(s or "")).strip()
    s = re.sub(r"\s+", " ", s)
    return (s[:42] or default)


def run(cfg):
    t0 = time.time()
    mode = (cfg.get("mode") or "auto").strip().lower()
    if mode not in ("reference", "auto", "text"):
        mode = "auto"
    source_path = (cfg.get("source") or "").strip()
    src = load_rgb(source_path)
    if src is None:
        return {"ok": False, "error": "无法读取当前图片，RAW 请先在编辑器预览/导出后再生成。", "code": "source"}
    info = analyze_image(src)
    boxes = face_boxes(src)
    out_dir = cfg.get("out_dir") or os.path.join(BASE, "..", "luts", "AI生成")
    out_dir = os.path.abspath(out_dir)
    os.makedirs(out_dir, exist_ok=True)
    base = safe_name(cfg.get("base") or os.path.splitext(os.path.basename(source_path))[0], "AI")
    use_flux = bool(cfg.get("use_flux"))
    prompt = (cfg.get("prompt") or "").strip()
    notes = []
    flux_path = None
    flux_dir = None
    if use_flux and mode in ("text", "auto"):
        if not prompt and mode == "auto":
            prompt = info["suggestions"][0]
        flux_dir = tempfile.mkdtemp(prefix="ibt_lutflux_")
        flux_path, ferr = flux_target(source_path, prompt, flux_dir, cfg.get("seed", 0))
        if flux_path:
            notes.append("已用本地 FLUX 生成调色目标，再提取色彩统计；不直接复制生成图。")
        elif ferr:
            notes.append(ferr + "；已回退到本地色彩目标。")

    candidates = []
    if mode == "reference":
        ref_path = (cfg.get("reference") or "").strip()
        ref = load_rgb(ref_path)
        if ref is None:
            return {"ok": False, "error": "请先选择一张参考图。", "code": "reference"}
        target = palette_target(src, ref, 0.80, boxes)
        plans = [
            ("参考·自然", 0.72, "保留更多原图色彩，适合日常"),
            ("参考·标准", 0.90, "最接近参考图的整体色调"),
            ("参考·浓郁", 1.0, "参考风格最强，适合做风格片"),
        ]
        base_target = target
    elif mode == "text":
        if prompt:
            names = styles_from_prompt(prompt, info["scene"], info["stats"], info["tone"])
        else:
            # 文字留空 = 随机给 3 个真正不同的方向，而不是每次同一组。
            pool = [k for k in STYLES.keys() if k != "高对比黑白"]
            try:
                random.seed(int(cfg.get("seed") or time.time_ns()))
            except Exception:
                random.seed(time.time_ns())
            names = random.sample(pool, 3)
        if flux_path:
            ref = load_rgb(flux_path)
            base_target = palette_target(src, ref, 0.82, boxes) if ref is not None else apply_style(src, STYLES[names[0]])
            plans = [
                ("AI·忠实", 0.78, "按 AI 目标提取的色调，保留原图结构"),
                ("AI·标准", 0.92, "色彩与影调更接近 AI 目标"),
                ("AI·浓郁", 1.0, "风格最明显，适合做封面"),
            ]
        else:
            base_target = None
            plans = []
            for i, name in enumerate(names[:3]):
                plans.append((name, 1.0, "按文字方向生成的本地色彩目标"))
    else:  # auto
        names = info["suggestions"][:3]
        if flux_path:
            ref = load_rgb(flux_path)
            base_target = palette_target(src, ref, 0.80, boxes) if ref is not None else None
            plans = [
                ("AI·自然", 0.76, "AI 场景识别 + 本地 FLUX 目标"),
                ("AI·标准", 0.90, "AI 场景识别 + 本地 FLUX 目标"),
                ("AI·浓郁", 1.0, "AI 场景识别 + 本地 FLUX 目标"),
            ]
        else:
            base_target = None
            plans = [(name, 1.0, "场景识别后自动选择的方向") for name in names]

    for i, (name, strength, desc) in enumerate(plans[:3]):
        if base_target is not None and mode in ("reference", "text") and use_flux:
            target = base_target
        elif base_target is not None:
            target = base_target
        else:
            # 自动/文字：每个方向生成自己的目标
            st = STYLES.get(name.split("·")[-1], STYLES["自然通透"])
            target = apply_style(src, st)
        table, fit_meta = fit_lut(src, target, strength=strength, seed=17 + i * 31)
        metrics = quality_metrics(src, target, table, boxes)
        cube_name = safe_name("%s_%s_%02d" % (base, name.replace("·", "_"), i + 1), "AI")
        cube_path = os.path.join(out_dir, cube_name + ".cube")
        n = 1
        while os.path.exists(cube_path):
            cube_path = os.path.join(out_dir, "%s_%d.cube" % (cube_name, n))
            n += 1
        save_cube(cube_path, table, name)
        preview = preview_data_url(src, table)
        candidates.append({
            "name": name,
            "path": cube_path,
            "preview": preview,
            "strength": strength,
            "desc": desc,
            "fit": fit_meta,
            "quality": metrics,
            "target": "flux" if flux_path else ("reference" if mode == "reference" else "algorithm"),
        })

    # 按综合分排序只用于显示顺序？保留用户选择的三个方向，不覆盖“浓郁/柔和”的顺序。
    if flux_dir:
        shutil.rmtree(flux_dir, ignore_errors=True)
    return {
        "ok": True,
        "mode": mode,
        "scene": info["scene"],
        "scene_scores": info["scene_scores"],
        "stats": info["stats"],
        "tone": info["tone"],
        "faces": info["faces"],
        "suggestions": info["suggestions"],
        "source": source_path,
        "source_name": os.path.basename(source_path),
        "use_flux": bool(flux_path),
        "notes": notes,
        "candidates": candidates,
        "elapsed": round(time.time() - t0, 2),
    }


def analyze_cmd(source_path):
    src = load_rgb(source_path)
    if src is None:
        return {"ok": False, "error": "无法读取当前图片"}
    return {"ok": True, **analyze_image(src), "source": source_path}


def main():
    if len(sys.argv) < 3:
        print(json.dumps({"ok": False, "error": "usage: lut_ai.py run|analyze <cfg> <result>"}))
        return
    cmd = sys.argv[1]
    if cmd == "analyze":
        res = analyze_cmd(sys.argv[2])
        out = sys.argv[3] if len(sys.argv) > 3 else ""
        if out:
            with open(out, "w", encoding="utf-8") as f:
                json.dump(res, f, ensure_ascii=False)
        print(json.dumps(res, ensure_ascii=False))
        return
    cfg_path, out_path = sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else ""
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    try:
        res = run(cfg)
    except Exception as ex:
        import traceback
        res = {"ok": False, "error": str(ex), "trace": traceback.format_exc()[-1200:]}
    if out_path:
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False)
    print(json.dumps(res, ensure_ascii=False))


if __name__ == "__main__":
    main()
