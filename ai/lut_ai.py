#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AI LUT 工作台（质量优先，本地离线）。

三个入口：
  reference : 当前图 + 参考图 -> 3 个强度的 3D LUT
  auto      : 当前图 -> 场景识别 -> 8 个风格方向的 3D LUT
  text      : 当前图 + 文字描述 -> 3 个风格 LUT；可选本地 FLUX 生成调色目标

核心不是“把照片像素直接当 LUT”，而是：
  1. 用场景/人脸/直方图做风格规划；
  2. 生成一个保留结构的“调色目标”；
  3. 用正则化多项式拟合 33³ LUT；
  4. 自动质检（ΔE、肤色、高光/暗部、色偏）后给 3 个候选。

输出标准 .cube，现有 C# LUT 引擎可直接套用。
"""
import base64
import hashlib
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
_FACE_MODEL_ASCII = None


def _ascii_face_model():
    """OpenCV 在 Windows 上不能直接读取含中文的 ONNX 路径。

    安装目录通常是「图片批量处理工具」，因此把人脸模型复制到一个纯 ASCII
    路径再加载；只复制一次，源模型更新时按文件大小重新同步。
    """
    global _FACE_MODEL_ASCII
    if _FACE_MODEL_ASCII:
        return _FACE_MODEL_ASCII
    src = os.path.abspath(FACE_MODEL)
    if src.isascii():
        _FACE_MODEL_ASCII = src
        return src
    candidates = []
    program_data = os.environ.get("ProgramData") or r"C:\ProgramData"
    candidates.append(os.path.join(program_data, "IBT", "face_detection_yunet.onnx"))
    public_dir = os.environ.get("PUBLIC") or r"C:\Users\Public"
    candidates.append(os.path.join(public_dir, "IBT", "face_detection_yunet.onnx"))
    candidates.append(os.path.join(tempfile.gettempdir(), "ibt_face_detection_yunet.onnx"))
    for dst in candidates:
        if not dst.isascii():
            continue
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if (not os.path.isfile(dst)) or os.path.getsize(dst) != os.path.getsize(src):
                shutil.copyfile(src, dst)
            if os.path.isfile(dst) and os.path.getsize(dst) == os.path.getsize(src):
                _FACE_MODEL_ASCII = dst
                return dst
        except Exception:
            continue
    # 全部失败时仍回退原路径：至少保留旧行为，不阻塞生成。
    _FACE_MODEL_ASCII = src
    return src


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
            _FACE_DET = cv2.FaceDetectorYN_create(_ascii_face_model(), "", (sw, sh), 0.6, 0.3, 5000)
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
        m = np.maximum(m * 0.65, face)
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


def suggest_styles(scene, st, tone, limit=8):
    """按场景/影调排序全部配方，自动匹配默认给 8 个不同方向。"""
    if scene == "portrait":
        pool = ["自然通透", "暖调胶片", "低饱和日系", "青橙电影",
                "冷调赛博", "高对比黑白", "冷调建筑", "暖食亮调"]
    elif scene == "landscape":
        pool = ["自然通透", "青橙电影", "低饱和日系", "暖调胶片",
                "冷调赛博", "高对比黑白", "冷调建筑", "暖食亮调"]
    elif scene == "food":
        pool = ["暖食亮调", "暖调胶片", "自然通透", "低饱和日系",
                "青橙电影", "高对比黑白", "冷调建筑", "冷调赛博"]
    elif scene == "architecture":
        pool = ["冷调建筑", "青橙电影", "高对比黑白", "自然通透",
                "低饱和日系", "暖调胶片", "冷调赛博", "暖食亮调"]
    else:
        pool = ["自然通透", "暖调胶片", "青橙电影", "低饱和日系",
                "冷调赛博", "高对比黑白", "冷调建筑", "暖食亮调"]
    if tone == "low":
        pool = ["青橙电影", "冷调赛博", "暖调胶片"] + pool
    elif tone == "high":
        pool = ["自然通透", "低饱和日系", "暖调胶片", "青橙电影"] + pool
    # 保留场景优先级，同时用完全部 8 个配方，去重后最多返回 limit 个。
    seen, out = set(), []
    for name in pool:
        if name in STYLES and name not in seen:
            seen.add(name)
            out.append(name)
        if len(out) >= max(1, int(limit)):
            break
    return out


PROMPT_RULES = [
    (("黑白", "mono", "b&w"), ["高对比黑白", "自然通透", "低饱和日系"]),
    (("青橙", "电影", "cinematic", "teal"), ["青橙电影", "冷调赛博", "暖调胶片"]),
    (("暖", "胶片", "复古", "film", "vintage"), ["暖调胶片", "自然通透", "低饱和日系"]),
    (("冷", "蓝", "赛博", "cyber", "blue"), ["冷调赛博", "冷调建筑", "青橙电影"]),
    (("低饱和", "日系", "清新", "淡", "pastel"), ["低饱和日系", "自然通透", "暖调胶片"]),
    (("食", "暖食", "food"), ["暖食亮调", "暖调胶片", "自然通透"]),
]


def prompt_matches_known(prompt):
    p = (prompt or "").lower()
    return any(any(k.lower() in p for k in keys) for keys, _ in PROMPT_RULES)


def _prompt_has(p, *keys):
    return any(k.lower() in p for k in keys)


def style_from_prompt(prompt):
    """把任意文字描述落到一组本地调色参数。

    已知关键词走命名配方；非关键词（例如“高级灰色”）不再悄悄退回场景默认，
    而是按描述生成一个可复现的自定义配方，避免看起来像随机结果。
    """
    p = (prompt or "").lower()
    st = dict(STYLES["自然通透"])

    if _prompt_has(p, "高级灰", "灰色", "灰调", "muted", "desatur"):
        # “高级灰”不是轻微降饱和，而是明显收色、压对比、抬暗部；否则在原图
        # 本身色彩很重时（例如紫色壁纸）看起来几乎没变化。
        st.update(saturation=0.34, contrast=0.94, shadows=0.035, fade=0.050,
                  warmth=0.0, tint=0.0, sh=(0.004, 0.004, 0.006), hi=(0.004, 0.004, 0.004))
    if _prompt_has(p, "黑白", "mono", "b&w"):
        st.update(saturation=0.0, contrast=1.18, fade=0.0)
    if _prompt_has(p, "低饱和", "褪色", "desatur"):
        st["saturation"] = min(st["saturation"], 0.72)
    if _prompt_has(p, "高对比", "硬朗", "contrast"):
        st["contrast"] = max(st["contrast"], 1.16)
    if _prompt_has(p, "柔", "柔和", "soft"):
        st.update(contrast=min(st["contrast"], 0.94), highlights=-0.026, saturation=min(st["saturation"], 0.94))
    if _prompt_has(p, "暖", "橙", "金", "日落", "warm"):
        st.update(warmth=st["warmth"] + 0.032, exposure=st["exposure"] * 1.008,
                  sh=(0.022, 0.010, -0.012), hi=(0.030, 0.014, -0.018))
    if _prompt_has(p, "冷", "蓝", "青", "cool"):
        st.update(warmth=st["warmth"] - 0.030, sh=(-0.010, 0.004, 0.026), hi=(0.006, 0.014, 0.030))
    if _prompt_has(p, "赛博", "霓虹", "neon", "cyber"):
        st.update(warmth=st["warmth"] - 0.018, saturation=max(st["saturation"], 1.08),
                  contrast=max(st["contrast"], 1.10), sh=(-0.012, 0.004, 0.034), hi=(0.014, 0.010, 0.040))
    if _prompt_has(p, "亮", "清新", "通透", "airy", "bright"):
        st.update(exposure=st["exposure"] * 1.035, shadows=max(st["shadows"], 0.032),
                  contrast=min(st["contrast"], 0.98))
    if _prompt_has(p, "暗", "低调", "moody", "dark"):
        st.update(exposure=st["exposure"] * 0.965, contrast=max(st["contrast"], 1.10),
                  shadows=min(st["shadows"], 0.006))
    if _prompt_has(p, "胶片", "film", "vintage", "复古"):
        st.update(fade=max(st["fade"], 0.05), saturation=min(st["saturation"], 0.95),
                  warmth=st["warmth"] + 0.018)
    if _prompt_has(p, "日系", "pastel", "淡"):
        st.update(exposure=st["exposure"] * 1.025, contrast=min(st["contrast"], 0.94),
                  saturation=min(st["saturation"], 0.82), shadows=max(st["shadows"], 0.038),
                  fade=max(st["fade"], 0.055))
    if _prompt_has(p, "电影", "cinematic"):
        st.update(contrast=max(st["contrast"], 1.10), highlights=min(st["highlights"], -0.030),
                  sh=(-0.008, 0.008, 0.020), hi=(0.026, 0.010, -0.022))

    # 同一句话必须得到同一套参数；未知描述也保留一点可控差异，而不是随机跳。
    h = hashlib.sha1((prompt or "").encode("utf-8")).hexdigest()
    def jitter(pos):
        return int(h[pos:pos + 4], 16) / 65535.0
    st["warmth"] = float(st.get("warmth", 0.0)) + (jitter(0) - 0.5) * 0.010
    st["tint"] = float(st.get("tint", 0.0)) + (jitter(4) - 0.5) * 0.008
    st["contrast"] = float(st.get("contrast", 1.0)) * (1.0 + (jitter(8) - 0.5) * 0.035)
    return st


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


def boost_style(style, strength=1.0, extended=False):
    """按用户风格强度放大/收敛配方，保留 1.0 为原始配方。

    只放大配方相对中性的偏移，不改变配方方向；例如暖调胶片会得到更明显的
    暖色、褪色和分离色调，而不是换一个风格。

    extended=True 仅用于 v2.78 的定向色调：允许更大的色温、饱和、对比和
    分离色调幅度；普通自适应/固定/参考/文字模式仍使用原来的保守上限。
    """
    s = max(0.5, min(1.8, float(strength or 1.0)))
    if extended:
        lim = {
            "exposure": (0.82, 1.20),
            "contrast": (0.70, 1.74),
            "saturation": (0.0, 1.85),
            "gamma": (0.78, 1.24),
            "warmth": (-0.17, 0.17),
            "tint": (-0.07, 0.07),
            "shadows": (-0.03, 0.22),
            "highlights": (-0.20, 0.04),
            "fade": (0.0, 0.26),
            "sep": 0.18,
        }
    else:
        lim = {
            "exposure": (0.86, 1.18),
            "contrast": (0.78, 1.44),
            "saturation": (0.0, 1.52),
            "gamma": (0.80, 1.20),
            "warmth": (-0.10, 0.10),
            "tint": (-0.05, 0.05),
            "shadows": (-0.03, 0.11),
            "highlights": (-0.13, 0.03),
            "fade": (0.0, 0.21),
            "sep": 0.09,
        }
    q = dict(style)
    q["exposure"] = max(lim["exposure"][0], min(lim["exposure"][1], 1.0 + (float(style.get("exposure", 1.0)) - 1.0) * s))
    q["contrast"] = max(lim["contrast"][0], min(lim["contrast"][1], 1.0 + (float(style.get("contrast", 1.0)) - 1.0) * s))
    q["saturation"] = max(lim["saturation"][0], min(lim["saturation"][1], 1.0 + (float(style.get("saturation", 1.0)) - 1.0) * s))
    q["gamma"] = max(lim["gamma"][0], min(lim["gamma"][1], 1.0 + (float(style.get("gamma", 1.0)) - 1.0) * s))
    q["warmth"] = max(lim["warmth"][0], min(lim["warmth"][1], float(style.get("warmth", 0.0)) * s))
    q["tint"] = max(lim["tint"][0], min(lim["tint"][1], float(style.get("tint", 0.0)) * s))
    q["shadows"] = max(lim["shadows"][0], min(lim["shadows"][1], float(style.get("shadows", 0.0)) * s))
    q["highlights"] = max(lim["highlights"][0], min(lim["highlights"][1], float(style.get("highlights", 0.0)) * s))
    q["fade"] = max(lim["fade"][0], min(lim["fade"][1], float(style.get("fade", 0.0)) * s))
    for key in ("sh", "hi"):
        v = np.array(style.get(key, (0.0, 0.0, 0.0)), np.float32) * s
        q[key] = tuple(np.clip(v, -lim["sep"], lim["sep"]).tolist())
    return q


# ---------------------------------------------------------------------------
# v2.75：每张图重新生成的自适应风格（8 个美术方向 + 强度采样）
# ---------------------------------------------------------------------------


def _clampf(v, lo, hi):
    return max(float(lo), min(float(hi), float(v)))


ADAPTIVE_LOOK_KEYS = (
    "warm_film", "teal_orange", "neon", "pastel",
    "bleach", "amber", "cool", "split",
)


# 每种方向有自己的取名池，避免出现“霓虹”配“低饱和”这种名不对图。
ADAPTIVE_NAME_POOLS = {
    "warm_film": (
        ("暖", "暮", "琥珀", "砂", "烛", "暮色"),
        ("金", "褐", "暖", "橙"),
        ("余晖", "暖影", "颗粒", "褪色", "深褐"),
    ),
    "teal_orange": (
        ("青", "橙", "海", "潮", "暮"),
        ("青", "橙", "金", "蓝"),
        ("高光", "冷影", "余晖", "硬调", "潮汐"),
    ),
    "neon": (
        ("霓", "夜", "电", "星", "紫"),
        ("蓝", "紫", "青", "粉"),
        ("霓虹", "夜色", "微光", "高光", "冷影"),
    ),
    "pastel": (
        ("雾", "棉", "晨", "雪", "云"),
        ("白", "粉", "灰", "蓝"),
        ("柔光", "薄雾", "低饱和", "晨光", "轻褪"),
    ),
    "bleach": (
        ("银", "盐", "灰", "铁", "霜"),
        ("灰", "银", "白", "青"),
        ("硬调", "褪色", "高反差", "冷影", "颗粒"),
    ),
    "amber": (
        ("琥珀", "夜", "烛", "暮", "沙"),
        ("金", "褐", "暖", "橙"),
        ("暗调", "暖影", "夜色", "余晖", "深褐"),
    ),
    "cool": (
        ("冷", "蓝", "冰", "雨", "岩"),
        ("蓝", "青", "银", "灰"),
        ("冷影", "夜色", "薄雾", "银调", "潮汐"),
    ),
    "split": (
        ("霞", "烟", "紫", "潮", "暮"),
        ("青", "紫", "粉", "蓝"),
        ("分离", "微光", "高光", "潮汐", "薄雾"),
    ),
}


# v2.77：用户可多选的色调生成方向。每组只改变配色/影调倾向，
# 不改变候选数量；同一方向仍会按种子生成不同强度的变体。
def _tone(family, exposure, contrast, saturation, warmth, tint,
          shadows, highlights, gamma, fade, sh=None, hi=None):
    return {
        "family": family,
        "ranges": {
            "exposure": exposure,
            "contrast": contrast,
            "saturation": saturation,
            "warmth": warmth,
            "tint": tint,
            "shadows": shadows,
            "highlights": highlights,
            "gamma": gamma,
            "fade": fade,
        },
        "sh": sh,
        "hi": hi,
    }


TONE_GROUPS = (
    ("冷色系", ("冷色", "鲜冷色", "反差冷色", "青蓝", "青绿", "银调")),
    ("暖色系", ("暖色", "反差暖色", "浓暖色", "鲜暖色", "亮暖色", "琥珀暖", "复古胶片")),
    ("影调", ("高饱和", "高对比", "反差色", "单色", "低饱和", "柔和", "暗黑", "日系")),
    ("风格", ("青橙", "霓虹", "粉彩", "赛博")),
)

TONE_DIRECTIONS = {
    "冷色": _tone("cool", (0.97, 1.06), (0.98, 1.14), (0.82, 1.02), (-0.075, -0.035),
                 (-0.010, 0.004), (0.02, 0.07), (-0.05, -0.01), (0.92, 1.02), (0.0, 0.035),
                 sh=((-0.06, -0.03), (0.0, 0.02), (0.05, 0.09)),
                 hi=((0.0, 0.03), (0.02, 0.04), (0.04, 0.07))),
    "鲜冷色": _tone("cool", (1.01, 1.08), (1.05, 1.18), (1.16, 1.36), (-0.070, -0.040),
                   (-0.008, 0.006), (0.01, 0.05), (-0.06, -0.02), (0.91, 0.98), (0.0, 0.02),
                   sh=((-0.07, -0.04), (0.0, 0.02), (0.06, 0.10)),
                   hi=((0.02, 0.04), (0.02, 0.04), (0.05, 0.08))),
    "反差冷色": _tone("cool", (0.95, 1.01), (1.30, 1.45), (0.78, 0.98), (-0.080, -0.045),
                     (-0.012, 0.002), (0.0, 0.03), (-0.10, -0.05), (0.86, 0.93), (0.0, 0.02),
                     sh=((-0.07, -0.04), (0.0, 0.02), (0.07, 0.11)),
                     hi=((0.02, 0.05), (0.02, 0.05), (0.07, 0.10))),
    "青蓝": _tone("cool", (0.98, 1.04), (1.00, 1.14), (0.85, 1.05), (-0.060, -0.030),
                 (-0.018, -0.005), (0.03, 0.08), (-0.04, 0.0), (0.92, 1.0), (0.02, 0.05),
                 sh=((-0.07, -0.04), (0.02, 0.04), (0.09, 0.13)),
                 hi=((0.02, 0.04), (0.03, 0.05), (0.05, 0.08))),
    "青绿": _tone("cool", (0.98, 1.05), (1.02, 1.16), (0.88, 1.08), (-0.045, -0.015),
                 (-0.012, 0.0), (0.03, 0.08), (-0.03, 0.01), (0.93, 1.02), (0.01, 0.04),
                 sh=((-0.06, -0.03), (0.03, 0.06), (0.05, 0.08)),
                 hi=((0.0, 0.03), (0.03, 0.05), (0.02, 0.05))),
    "银调": _tone("bleach", (0.96, 1.03), (1.15, 1.30), (0.46, 0.60), (-0.050, -0.020),
                 (-0.008, 0.004), (0.0, 0.04), (-0.06, -0.02), (0.90, 0.98), (0.0, 0.03),
                 sh=((-0.02, -0.005), (0.0, 0.01), (0.015, 0.035)),
                 hi=((0.02, 0.04), (0.02, 0.04), (0.02, 0.04))),
    "暖色": _tone("warm_film", (0.99, 1.06), (1.00, 1.12), (0.92, 1.08), (0.04, 0.07),
                 (0.0, 0.014), (0.04, 0.09), (-0.04, 0.0), (0.96, 1.04), (0.06, 0.12),
                 sh=((0.03, 0.06), (0.015, 0.03), (-0.03, -0.01)),
                 hi=((0.04, 0.07), (0.02, 0.04), (-0.03, -0.01))),
    "反差暖色": _tone("amber", (0.95, 1.01), (1.30, 1.45), (0.95, 1.12), (0.07, 0.10),
                     (0.005, 0.02), (0.02, 0.06), (-0.09, -0.04), (0.88, 0.95), (0.0, 0.03),
                     sh=((0.04, 0.07), (0.02, 0.04), (-0.04, -0.01)),
                     hi=((0.07, 0.10), (0.03, 0.05), (-0.05, -0.02))),
    "浓暖色": _tone("amber", (0.94, 1.0), (1.18, 1.32), (1.16, 1.34), (0.08, 0.11),
                   (0.008, 0.024), (0.06, 0.12), (-0.05, -0.01), (1.0, 1.08), (0.03, 0.07),
                   sh=((0.05, 0.08), (0.02, 0.04), (-0.02, -0.005)),
                   hi=((0.08, 0.11), (0.03, 0.05), (-0.03, -0.01))),
    "鲜暖色": _tone("amber", (1.03, 1.10), (1.08, 1.20), (1.20, 1.38), (0.055, 0.085),
                   (0.004, 0.018), (0.04, 0.09), (-0.04, 0.0), (0.96, 1.03), (0.01, 0.04),
                   sh=((0.03, 0.06), (0.02, 0.04), (-0.02, 0.0)),
                   hi=((0.06, 0.09), (0.03, 0.05), (-0.02, 0.0))),
    "亮暖色": _tone("warm_film", (1.08, 1.15), (0.94, 1.05), (0.95, 1.10), (0.035, 0.06),
                   (0.0, 0.012), (0.08, 0.13), (-0.02, 0.01), (1.03, 1.10), (0.05, 0.10),
                   sh=((0.03, 0.06), (0.02, 0.04), (-0.02, 0.0)),
                   hi=((0.04, 0.07), (0.03, 0.05), (-0.02, 0.0))),
    "琥珀暖": _tone("amber", (0.96, 1.02), (1.10, 1.22), (1.00, 1.16), (0.09, 0.12),
                   (0.01, 0.025), (0.05, 0.11), (-0.03, 0.01), (1.02, 1.10), (0.04, 0.08),
                   sh=((0.05, 0.08), (0.02, 0.04), (-0.03, -0.01)),
                   hi=((0.09, 0.12), (0.04, 0.06), (-0.04, -0.02))),
    "复古胶片": _tone("warm_film", (0.98, 1.04), (0.98, 1.08), (0.82, 0.98), (0.03, 0.06),
                     (0.0, 0.015), (0.06, 0.11), (-0.03, 0.0), (0.98, 1.06), (0.14, 0.20),
                     sh=((0.03, 0.06), (0.02, 0.04), (-0.02, 0.0)),
                     hi=((0.04, 0.07), (0.03, 0.05), (-0.02, 0.0))),
    "高饱和": _tone("neon", (1.00, 1.06), (1.05, 1.16), (1.35, 1.50), (-0.015, 0.015),
                   (-0.005, 0.005), (0.01, 0.05), (-0.04, 0.0), (0.92, 1.0), (0.0, 0.02),
                   sh=((-0.015, 0.005), (0.0, 0.015), (0.01, 0.03)),
                   hi=((0.01, 0.03), (0.01, 0.03), (0.0, 0.02))),
    "高对比": _tone("bleach", (0.96, 1.02), (1.40, 1.50), (0.92, 1.10), (-0.01, 0.02),
                   (-0.004, 0.004), (0.0, 0.02), (-0.10, -0.05), (0.84, 0.91), (0.0, 0.02),
                   sh=((-0.02, 0.0), (0.0, 0.01), (0.01, 0.03)),
                   hi=((0.01, 0.03), (0.01, 0.03), (0.01, 0.03))),
    "反差色": _tone("split", (0.95, 1.01), (1.30, 1.45), (0.98, 1.16), (-0.01, 0.03),
                   (-0.01, 0.01), (0.0, 0.03), (-0.08, -0.03), (0.88, 0.95), (0.0, 0.02),
                   sh=((-0.07, -0.04), (0.01, 0.03), (0.08, 0.11)),
                   hi=((0.07, 0.10), (0.01, 0.03), (-0.05, -0.02))),
    "单色": _tone("bleach", (0.98, 1.04), (1.05, 1.22), (0.005, 0.020), (0.0, 0.0),
                 (0.0, 0.0), (0.02, 0.06), (-0.05, -0.01), (0.95, 1.03), (0.0, 0.02),
                 sh=((0.0, 0.0), (0.0, 0.0), (0.0, 0.0)),
                 hi=((0.0, 0.0), (0.0, 0.0), (0.0, 0.0))),
    "低饱和": _tone("pastel", (0.99, 1.05), (0.95, 1.06), (0.55, 0.72), (-0.01, 0.02),
                   (-0.006, 0.006), (0.06, 0.11), (-0.02, 0.02), (1.02, 1.09), (0.08, 0.14),
                   sh=((0.02, 0.05), (0.01, 0.03), (0.02, 0.05)),
                   hi=((0.02, 0.05), (0.02, 0.04), (0.0, 0.03))),
    "柔和": _tone("pastel", (1.02, 1.08), (0.82, 0.92), (0.80, 0.96), (0.0, 0.03),
                 (-0.004, 0.008), (0.09, 0.14), (-0.01, 0.02), (1.05, 1.12), (0.10, 0.16),
                 sh=((0.03, 0.06), (0.03, 0.05), (0.02, 0.05)),
                 hi=((0.03, 0.06), (0.03, 0.05), (0.01, 0.04))),
    "暗黑": _tone("bleach", (0.87, 0.93), (1.28, 1.42), (0.50, 0.68), (-0.02, 0.01),
                 (-0.005, 0.005), (-0.005, 0.015), (-0.09, -0.04), (0.82, 0.90), (0.0, 0.02),
                 sh=((-0.03, -0.01), (0.0, 0.01), (0.02, 0.04)),
                 hi=((0.0, 0.02), (0.0, 0.02), (0.01, 0.03))),
    "日系": _tone("pastel", (1.06, 1.12), (0.88, 0.98), (0.85, 1.0), (-0.01, 0.02),
                 (-0.008, 0.004), (0.09, 0.14), (-0.02, 0.01), (1.04, 1.10), (0.08, 0.14),
                 sh=((0.02, 0.04), (0.03, 0.05), (0.03, 0.05)),
                 hi=((0.03, 0.05), (0.03, 0.05), (0.02, 0.04))),
    "青橙": _tone("teal_orange", (0.98, 1.04), (1.20, 1.34), (1.00, 1.16), (0.0, 0.03),
                 (-0.006, 0.006), (0.0, 0.04), (-0.06, -0.02), (0.88, 0.96), (0.0, 0.03),
                 sh=((-0.07, -0.04), (0.02, 0.04), (0.07, 0.10)),
                 hi=((0.07, 0.10), (0.02, 0.04), (-0.04, -0.01))),
    "霓虹": _tone("neon", (0.97, 1.03), (1.14, 1.28), (1.28, 1.45), (-0.05, -0.02),
                 (-0.02, 0.0), (0.0, 0.04), (-0.08, -0.04), (0.86, 0.94), (0.0, 0.02),
                 sh=((-0.05, -0.02), (0.0, 0.02), (0.08, 0.12)),
                 hi=((0.06, 0.10), (0.0, 0.03), (0.06, 0.10))),
    "粉彩": _tone("pastel", (1.04, 1.10), (0.88, 0.98), (0.62, 0.80), (-0.01, 0.02),
                 (0.015, 0.03), (0.10, 0.15), (-0.02, 0.01), (1.05, 1.12), (0.10, 0.16),
                 sh=((0.03, 0.06), (0.01, 0.03), (0.03, 0.06)),
                 hi=((0.04, 0.07), (0.02, 0.04), (0.02, 0.05))),
    "赛博": _tone("neon", (0.96, 1.02), (1.25, 1.40), (1.25, 1.42), (-0.07, -0.03),
                 (-0.025, -0.005), (0.0, 0.03), (-0.09, -0.05), (0.84, 0.92), (0.0, 0.02),
                 sh=((-0.06, -0.03), (0.0, 0.02), (0.09, 0.13)),
                 hi=((0.02, 0.05), (0.02, 0.05), (0.08, 0.12))),
}


# v2.78：定向色调的整体强调倍数。v2.77 在强图上看似有方向、在普通照片
# 和带 FLUX 的结果里会被底图/通用艺术层稀释；这里把方向参数整体拉开，
# 但仍保留各方向内部的强弱采样，不会变成 8 个固定参数。
TONE_FAMILY_GAIN = {
    "cool": 1.22,
    "warm_film": 1.24,
    "amber": 1.26,
    "bleach": 1.18,
    "neon": 1.24,
    "pastel": 1.12,
    "split": 1.22,
    "teal_orange": 1.26,
}


def _tone_scale(value, gain=1.0):
    """围绕中性值 1.0 放大影调参数，保留原本的高低方向。"""
    return 1.0 + (float(value) - 1.0) * float(gain)


def _tone_style(tone, base, rng, scene):
    spec = TONE_DIRECTIONS[tone]
    style = _adaptive_family_style(spec["family"], base, rng, scene)
    for key, rng_pair in spec["ranges"].items():
        style[key] = rng.uniform(float(rng_pair[0]), float(rng_pair[1]))
    for key in ("sh", "hi"):
        if spec.get(key):
            style[key] = tuple(round(rng.uniform(float(lo), float(hi)), 5)
                               for lo, hi in spec[key])
    gain = TONE_FAMILY_GAIN.get(spec["family"], 1.18)
    for key in ("exposure", "contrast", "saturation", "gamma"):
        style[key] = _tone_scale(style[key], gain)
    for key in ("warmth", "tint", "shadows", "highlights", "fade"):
        style[key] = float(style[key]) * gain
    style["sh"] = tuple(round(float(x) * gain, 5) for x in style.get("sh", (0.0, 0.0, 0.0)))
    style["hi"] = tuple(round(float(x) * gain, 5) for x in style.get("hi", (0.0, 0.0, 0.0)))
    portrait = scene == "portrait"
    # 人像不再把整张图压成“微冷/微暖”：皮肤由 protect_adaptive_target 的
    # 肤色掩罩单独保护，背景、天空和阴影仍保留明确的定向色调。
    style["exposure"] = _clampf(style["exposure"], 0.82, 1.20)
    style["contrast"] = _clampf(style["contrast"], 0.68, 1.70)
    style["saturation"] = _clampf(style["saturation"], 0.0, 1.45 if portrait else 1.78)
    style["warmth"] = _clampf(style["warmth"], -0.135 if portrait else -0.16,
                              0.135 if portrait else 0.16)
    style["tint"] = _clampf(style["tint"], -0.06, 0.06)
    style["shadows"] = _clampf(style["shadows"], -0.01, 0.20)
    style["highlights"] = _clampf(style["highlights"], -0.19, 0.04)
    style["gamma"] = _clampf(style["gamma"], 0.78, 1.24)
    style["fade"] = _clampf(style["fade"], 0.0, 0.27)
    return style



def _normalize_tone_dirs(raw):
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    out = []
    for item in raw:
        name = str(item or "").strip()
        if name in TONE_DIRECTIONS and name not in out:
            out.append(name)
    return out


def _adaptive_base_style(st, scene):
    """按当前图得到一个轻校正起点，不把本来鲜艳的图先洗灰。"""
    median = float(st.get("median", 0.5))
    contrast = float(st.get("contrast", 0.60))
    sat = float(st.get("saturation", 0.32))
    warmth = float(st.get("warmth", 0.0))
    p5 = float(st.get("p5", 0.05))
    p95 = float(st.get("p95", 0.95))
    portrait = scene == "portrait"

    exposure = _clampf(1.0 + (0.50 - median) * 0.10, 0.94, 1.08)
    contrast_base = _clampf(1.0 + (0.60 - contrast) * 0.12, 0.98, 1.08)
    sat_base = _clampf(1.0 + (0.34 - sat) * 0.10, 0.93, 1.07)
    if portrait:
        sat_base = min(sat_base, 1.06)
    shadows = _clampf((0.065 - p5) * 0.30, 0.0, 0.03)
    highlights = _clampf(-max(0.0, p95 - 0.90) * 0.30, -0.03, 0.0)
    return {
        "exposure": round(exposure, 5),
        "contrast": round(contrast_base, 5),
        "saturation": round(sat_base, 5),
        "warmth": round(_clampf(-warmth * 0.10, -0.02, 0.02), 5),
        "tint": 0.0,
        "shadows": round(shadows, 5),
        "highlights": round(highlights, 5),
        "gamma": 1.0,
        "fade": round(_clampf(0.022 + max(0.0, 0.36 - sat) * 0.06, 0.0, 0.06), 5),
        "sh": (0.0, 0.0, 0.0),
        "hi": (0.0, 0.0, 0.0),
    }


def _adaptive_family_style(family, base, rng, scene):
    """按一个明确的美术方向生成强度足够的连续配方。

    参数不是固定查表：每个区间都带随机幅度和微小色相偏移，同一张图每次
    生成都会得到不同的强弱组合；图像统计只提供中性起点和曝光/对比/饱和
    的轻度校正。
    """
    portrait = scene == "portrait"
    sat_hi = 1.18 if portrait else 1.50
    b = base
    u = rng.uniform

    if family == "warm_film":
        warm = b["warmth"] + u(0.060, 0.100)
        tint = b["tint"] + u(0.006, 0.020)
        con = b["contrast"] + u(0.07, 0.16)
        sat = b["saturation"] * u(0.94, 1.12)
        exp = b["exposure"] + u(-0.01, 0.04)
        sh = b["shadows"] + u(0.04, 0.09)
        hi = b["highlights"] - u(0.03, 0.06)
        gam = u(0.96, 1.04)
        fade = u(0.10, 0.18)
        sht = (u(0.045, 0.075), u(0.015, 0.030), -u(0.030, 0.055))
        hit = (u(0.060, 0.090), u(0.020, 0.040), -u(0.030, 0.055))
    elif family == "teal_orange":
        warm = b["warmth"] + u(0.0, 0.03)
        tint = b["tint"] + u(-0.008, 0.008)
        con = b["contrast"] + u(0.19, 0.30)
        sat = b["saturation"] * u(0.95, 1.15)
        exp = b["exposure"] + u(-0.02, 0.02)
        sh = b["shadows"] + u(0.0, 0.04)
        hi = b["highlights"] - u(0.05, 0.09)
        gam = u(0.86, 0.95)
        fade = u(0.01, 0.05)
        sht = (-u(0.060, 0.090), u(0.020, 0.040), u(0.060, 0.100))
        hit = (u(0.060, 0.100), u(0.020, 0.040), -u(0.040, 0.070))
    elif family == "neon":
        warm = b["warmth"] - u(0.02, 0.06)
        tint = b["tint"] - u(0.01, 0.03)
        con = b["contrast"] + u(0.13, 0.27)
        sat = b["saturation"] * u(1.15, 1.40)
        exp = b["exposure"] + u(-0.03, 0.02)
        sh = b["shadows"] + u(0.0, 0.05)
        hi = b["highlights"] - u(0.06, 0.10)
        gam = u(0.84, 0.94)
        fade = u(0.0, 0.04)
        sht = (-u(0.040, 0.080), u(0.0, 0.020), u(0.080, 0.120))
        hit = (u(0.060, 0.100), u(0.0, 0.030), u(0.060, 0.100))
    elif family == "pastel":
        con = b["contrast"] - u(0.18, 0.28)
        sat = b["saturation"] * u(0.55, 0.75)
        exp = b["exposure"] + u(0.04, 0.09)
        sh = b["shadows"] + u(0.08, 0.13)
        hi = b["highlights"] - u(0.01, 0.04)
        gam = u(1.04, 1.14)
        fade = u(0.13, 0.20)
        warm = b["warmth"] + u(-0.01, 0.02)
        tint = b["tint"] + u(-0.008, 0.008)
        sht = (u(0.020, 0.050), u(0.020, 0.040), u(0.030, 0.060))
        hit = (u(0.030, 0.060), u(0.020, 0.040), u(0.0, 0.030))
    elif family == "bleach":
        warm = b["warmth"] + u(-0.02, 0.02)
        tint = 0.0
        con = b["contrast"] + u(0.24, 0.38)
        sat = b["saturation"] * u(0.38, 0.58)
        exp = b["exposure"] + u(-0.02, 0.03)
        sh = b["shadows"] + u(-0.01, 0.02)
        hi = b["highlights"] - u(0.05, 0.10)
        gam = u(0.90, 0.98)
        fade = u(0.02, 0.07)
        sht = (-u(0.020, 0.040), u(0.0, 0.010), u(0.030, 0.050))
        hit = (u(0.010, 0.030), u(0.010, 0.020), u(0.010, 0.030))
    elif family == "amber":
        warm = b["warmth"] + u(0.06, 0.10)
        tint = b["tint"] + u(0.005, 0.020)
        con = b["contrast"] + u(0.12, 0.24)
        sat = b["saturation"] * u(0.88, 1.08)
        exp = b["exposure"] - u(0.04, 0.09)
        sh = b["shadows"] + u(0.08, 0.14)
        hi = b["highlights"] - u(0.02, 0.06)
        gam = u(1.04, 1.14)
        fade = u(0.04, 0.09)
        sht = (u(0.050, 0.080), u(0.020, 0.040), -u(0.020, 0.040))
        hit = (u(0.080, 0.110), u(0.030, 0.050), -u(0.040, 0.060))
    elif family == "cool":
        warm = b["warmth"] - u(0.07, 0.11)
        tint = b["tint"] + u(-0.01, 0.01)
        con = b["contrast"] + u(0.15, 0.27)
        sat = b["saturation"] * u(0.78, 0.96)
        exp = b["exposure"] + u(0.0, 0.05)
        sh = b["shadows"] + u(0.0, 0.03)
        hi = b["highlights"] - u(0.03, 0.07)
        gam = u(0.92, 1.0)
        fade = u(0.0, 0.03)
        sht = (-u(0.030, 0.050), u(0.0, 0.020), u(0.060, 0.090))
        hit = (u(0.020, 0.040), u(0.020, 0.040), u(0.040, 0.070))
    else:  # split
        warm = b["warmth"] + u(-0.02, 0.04)
        tint = b["tint"] + u(-0.02, 0.02)
        con = b["contrast"] + u(0.10, 0.22)
        sat = b["saturation"] * u(0.78, 1.02)
        exp = b["exposure"] + u(-0.01, 0.04)
        sh = b["shadows"] + u(0.02, 0.06)
        hi = b["highlights"] - u(0.03, 0.06)
        gam = u(0.94, 1.02)
        fade = u(0.03, 0.08)
        sht = (-u(0.050, 0.080), u(0.0, 0.020), u(0.080, 0.110))
        hit = (u(0.080, 0.110), u(0.010, 0.030), -u(0.040, 0.070))

    if portrait:
        sat_hi = 1.18
        warm = _clampf(warm, -0.075, 0.075)
        tint = _clampf(tint, -0.03, 0.03)
    return {
        "exposure": _clampf(exp, 0.88, 1.16),
        "contrast": _clampf(con, 0.76, 1.50),
        "saturation": _clampf(sat, 0.40, sat_hi),
        "warmth": _clampf(warm, -0.11, 0.11),
        "tint": _clampf(tint, -0.05, 0.05),
        "shadows": _clampf(sh, 0.0, 0.16),
        "highlights": _clampf(hi, -0.16, 0.03),
        "gamma": _clampf(gam, 0.80, 1.22),
        "fade": _clampf(fade, 0.0, 0.23),
        "sh": tuple(round(float(x), 5) for x in sht),
        "hi": tuple(round(float(x), 5) for x in hit),
    }


def _adaptive_signature(style):
    return (
        float(style.get("exposure", 1.0)),
        float(style.get("contrast", 1.0)),
        float(style.get("saturation", 1.0)),
        float(style.get("warmth", 0.0)),
        float(style.get("tint", 0.0)),
        float(style.get("shadows", 0.0)),
        float(style.get("highlights", 0.0)),
        float(style.get("gamma", 1.0)),
        float(style.get("fade", 0.0)),
    )


def _adaptive_distance(a, b):
    # 归一化到同一量级，避免 exposure/gamma 的小差异被忽视。
    weights = (3.0, 2.4, 2.0, 2.2, 1.6, 1.4, 1.4, 1.0, 1.6)
    return math.sqrt(sum((((x - y) * w) ** 2) for x, y, w in zip(a, b, weights)))


def _style_is_cool(style):
    """粗略判断一个配方是否偏冷；用于人像双层时避免冷调叠冷调。"""
    if style.get("look") in ("cool", "neon", "bleach"):
        return True
    if float(style.get("warmth", 0.0)) < -0.018:
        return True
    return float(style.get("saturation", 1.0)) < 0.55 and float(style.get("warmth", 0.0)) <= 0.0


def _adaptive_name(style, st, rng, used, avoid=None, family=None, relax_texture=False):
    avoid = avoid or set()
    used_textures = {str(n).split("·")[-1] for n in used if "·" in str(n)}
    moods, colors, textures = ADAPTIVE_NAME_POOLS.get(
        family, (("雾", "暮", "晨"), ("青", "蓝", "灰"), ("柔光", "暗调", "薄雾")))
    moods = list(moods)
    colors = list(colors)
    textures = list(textures)
    if float(st.get("median", 0.5)) < 0.38:
        moods += ["夜", "墨", "暗"]
    elif float(st.get("median", 0.5)) > 0.64:
        moods += ["晨", "晴", "白"]

    for _ in range(120):
        name = rng.choice(moods) + rng.choice(colors) + "·" + rng.choice(textures)
        head = name.split("·")[0]
        if any(head[i] == head[i + 1] for i in range(len(head) - 1)):
            continue
        if len(head) >= 4 and head[:2] == head[2:4]:
            continue
        texture = name.split("·")[-1]
        if texture in used_textures and not relax_texture:
            continue
        if name not in STYLES and name not in used and name not in avoid:
            return name
    n = 1
    while ("新调·%02d" % n) in used or ("新调·%02d" % n) in avoid:
        n += 1
    return "新调·%02d" % n


def _adaptive_desc(style, family=None):
    tags = []
    warm = float(style.get("warmth", 0.0))
    sat = float(style.get("saturation", 1.0))
    con = float(style.get("contrast", 1.0))
    if warm > 0.025:
        tags.append("暖调")
    elif warm < -0.020:
        tags.append("冷调")
    if sat < 0.78:
        tags.append("低饱和")
    elif sat > 1.10:
        tags.append("浓彩")
    if con > 1.16:
        tags.append("硬朗")
    elif con < 0.92:
        tags.append("柔和")
    if float(style.get("fade", 0.0)) > 0.085:
        tags.append("轻褪色")
    # 不把内部方向名写进候选描述：每次生成只按本图实际参数给标签，
    # 避免用户看到“又是那 8 个固定名字”。
    return "本图专属 · " + (" / ".join(tags) if tags else "均衡影调")


def adaptive_style_plan(info, seed=0, count=8, avoid_names=None):
    """按当前图像统计重新生成一组强度足够的风格，不复用固定 STYLES 配方。"""
    st = info.get("stats") or {}
    scene = info.get("scene") or "generic"
    base = _adaptive_base_style(st, scene)
    rng = random.Random(int(seed) & 0x7FFFFFFF if seed else int(time.time_ns() & 0x7FFFFFFF))
    fixed_sigs = [_adaptive_signature(s) for s in STYLES.values()]
    avoid = set(str(x) for x in (avoid_names or []) if x)
    families = list(ADAPTIVE_LOOK_KEYS)
    rng.shuffle(families)
    chosen = []

    # 先从 8 个美术方向各取一个；拒绝离固定配方太近、或彼此太像的组合。
    for attempt in range(800):
        family = families[attempt % len(families)]
        style = _adaptive_family_style(family, base, rng, scene)
        sig = _adaptive_signature(style)
        if min(_adaptive_distance(sig, f) for f in fixed_sigs) < 0.030:
            continue
        if any(_adaptive_distance(sig, _adaptive_signature(x[0])) < 0.075 for x in chosen):
            continue
        chosen.append((style, family))
        if len(chosen) >= count:
            break

    # 极端纯色/低对比图仍可能凑不满；放宽组内距离，但保持每个方向仍有差异。
    while len(chosen) < count:
        family = rng.choice(families)
        style = _adaptive_family_style(family, base, rng, scene)
        sig = _adaptive_signature(style)
        if all(_adaptive_distance(sig, _adaptive_signature(x[0])) > 0.018 for x in chosen):
            chosen.append((style, family))

    used = set()
    out = []
    for style, family in chosen[:count]:
        name = _adaptive_name(style, st, rng, used, avoid, family)
        used.add(name)
        out.append({
            "name": name,
            "style": style,
            "desc": _adaptive_desc(style, family),
            "look": family,
        })
    return out


def tone_style_plan(info, tones, seed=0, count=8, avoid_names=None):
    """按用户选中的色调方向生成候选；未选时保持 v2.76 的原自动逻辑。"""
    tones = _normalize_tone_dirs(tones)
    if not tones:
        return adaptive_style_plan(info, seed=seed, count=count, avoid_names=avoid_names)

    st = info.get("stats") or {}
    scene = info.get("scene") or "generic"
    base = _adaptive_base_style(st, scene)
    rng = random.Random(int(seed) & 0x7FFFFFFF if seed else int(time.time_ns() & 0x7FFFFFFF))
    avoid = set(str(x) for x in (avoid_names or []) if x)

    # 方向先打乱再轮流分配：选得少时每个方向都有候选，选得多时只取其中 8 个。
    order = list(tones)
    rng.shuffle(order)
    if len(order) >= count:
        assigned = rng.sample(order, count)
    else:
        assigned = []
        while len(assigned) < count:
            for tone in order:
                if len(assigned) >= count:
                    break
                assigned.append(tone)
        rng.shuffle(assigned)

    chosen = []
    for tone in assigned:
        best = None
        for _ in range(80):
            style = _tone_style(tone, base, rng, scene)
            sig = _adaptive_signature(style)
            if all(_adaptive_distance(sig, _adaptive_signature(x[0])) > 0.012
                   for x in chosen):
                best = style
                break
            if best is None:
                best = style
        chosen.append((best, tone))

    used = set()
    out = []
    for style, tone in chosen[:count]:
        family = TONE_DIRECTIONS[tone]["family"]
        name = _adaptive_name(style, st, rng, used, avoid, family,
                              relax_texture=True)
        used.add(name)
        out.append({
            "name": name,
            "style": style,
            "desc": "%s · %s" % (tone, _adaptive_desc(style, family)),
            "look": family,
            "tone": tone,
        })
    return out


def _double_second_plans(plans, seed=0, portrait=False):
    """为每个自适应主调挑一个不同方向的第二层，避免两层同方向。

    优先从与主调差异最大的 3 个方向里随机取一个，让双层结果既有互补，
    又不会每次生成都固定同一对组合。
    """
    rng = random.Random((int(seed) if seed else int(time.time_ns())) & 0x7FFFFFFF)
    out = []
    used_seconds = set()
    for i, primary in enumerate(plans):
        psig = _adaptive_signature(primary["style"])
        ranked = []
        for j, other in enumerate(plans):
            if i == j or other.get("name") == primary.get("name"):
                continue
            if other.get("name") in used_seconds:
                continue
            if primary.get("look") and other.get("look") == primary.get("look"):
                continue
            d = _adaptive_distance(psig, _adaptive_signature(other["style"]))
            ranked.append((d, j, other))
        if not ranked:
            ranked = [(0.0, j, q) for j, q in enumerate(plans)
                      if j != i and q.get("name") != primary.get("name") and q.get("name") not in used_seconds]
        if not ranked:
            ranked = [(0.0, j, q) for j, q in enumerate(plans) if j != i and q.get("name") != primary.get("name")]
        ranked.sort(key=lambda x: x[0], reverse=True)
        # 人像 + 冷调主调时，优先用暖调/中性第二层，避免两层叠加把皮肤染蓝。
        if portrait and _style_is_cool(primary.get("style", {})):
            warm = [x for x in ranked if not _style_is_cool(x[2].get("style", {}))]
            if warm:
                ranked = warm
        top = ranked[:min(3, len(ranked))]
        _, _, second = rng.choice(top)
        used_seconds.add(second["name"])
        alpha = round(0.38 + rng.random() * 0.16, 2)
        out.append({
            "name": second["name"],
            "style": second["style"],
            "desc": second.get("desc", ""),
            "tone": second.get("tone"),
            "alpha": alpha,
        })
    return out


def _fixed_second_plans(names, portrait=False):
    """固定配方模式的第二层：按配方距离确定性配对，便于复现。"""
    out = []
    all_names = list(STYLES.keys())
    used_seconds = set()
    for name in names:
        primary = STYLES.get(name, STYLES["自然通透"])
        psig = _adaptive_signature(primary)
        ranked = []
        for other in all_names:
            if other == name or other in used_seconds:
                continue
            d = _adaptive_distance(psig, _adaptive_signature(STYLES[other]))
            ranked.append((d, other))
        if not ranked:
            ranked = [(0.0, other) for other in all_names if other != name and other not in used_seconds]
        ranked.sort(key=lambda x: x[0], reverse=True)
        # 固定模式下同样保护人像：冷调主调优先配非冷第二层。
        if portrait and _style_is_cool(primary):
            warm = [x for x in ranked if not _style_is_cool(STYLES[x[1]])]
            if warm:
                ranked = warm
        second = ranked[0][1] if ranked else "自然通透"
        used_seconds.add(second)
        out.append({
            "name": second,
            "style": STYLES[second],
            "desc": "固定配方第二层",
            # 固定模式用稳定浓度，避免同一次设置每次结果漂移。
            "alpha": 0.42,
        })
    return out


def portrait_shadow_mask(rgb):
    """冷色阴影脸的补充遮罩：蓝通道高于绿/红、亮度中等的区域。

    部分人像的肤色在阴影里偏蓝紫，YCbCr 会把它判成非肤色。仅用于双层人像保护，
    不影响单层结果；正脸、侧脸和脖子阴影都能覆盖，暖色天空/花丛不会被误选。
    """
    r = rgb[..., 0]
    g = rgb[..., 1]
    b = rgb[..., 2]
    y = luma(rgb)
    m = ((b > g + 0.015) & (b > r + 0.010) & (y > 0.10) & (y < 0.86)).astype(np.float32)
    m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))
    m = cv2.GaussianBlur(m, (0, 0), max(1.0, min(rgb.shape[:2]) * 0.012))
    return np.clip(m, 0, 1)


def protect_adaptive_target(src, target, boxes=None, skin_keep=0.28,
                            extra_mask=None, extra_pull=0.0):
    """强风格下保住肤色、高光和暗部，避免脏脸/死黑/死白。"""
    skin = skin_mask(src, boxes)
    if float(skin.mean()) > 0.002:
        # 默认只让肤色吃到 28% 的目标色；双层第二层可传更低值进一步保护。
        keep_skin = max(0.0, min(1.0, float(skin_keep)))
        keep = keep_skin + (1.0 - keep_skin) * (1.0 - skin[:, :, None])
        target = src * (1.0 - keep) + target * keep
    if extra_mask is not None and float(extra_pull) > 0.0:
        # 冷色阴影脸回拉到中性肤色，而不是原图里的蓝紫阴影。
        l = luma(src)[..., None]
        neutral = np.concatenate([l * 1.03, l * 0.995, l * 0.95], axis=2)
        pull = np.clip(extra_mask, 0, 1)[..., None] * max(0.0, min(1.0, float(extra_pull)))
        target = target * (1.0 - pull) + neutral * pull
    l = luma(src)[..., None]
    protect = np.clip((l - 0.90) / 0.10, 0, 1) + np.clip((0.08 - l) / 0.08, 0, 1)
    target = target * (1.0 - protect * 0.32) + src * (protect * 0.32)
    return clip01(target)


# v2.78：定向色调的艺术分离不再统一“冷暗部 + 暖高光”，否则会反向抵消
# 用户选择的冷色/暖色；每个方向组使用自己的暗部/高光色相。
TONE_ART_GRADE = {
    "cool": ((-0.010, 0.006, 0.050), (0.004, 0.025, 0.045)),
    "warm_film": ((0.040, 0.015, -0.020), (0.080, 0.035, -0.045)),
    "amber": ((0.050, 0.018, -0.030), (0.090, 0.040, -0.050)),
    "bleach": ((-0.008, 0.004, 0.040), (0.030, 0.030, 0.020)),
    "neon": ((-0.020, 0.000, 0.070), (0.060, -0.010, 0.060)),
    "pastel": ((0.025, 0.020, 0.035), (0.035, 0.025, 0.025)),
    "split": ((-0.030, 0.025, 0.070), (0.080, 0.020, -0.050)),
    "teal_orange": ((-0.035, 0.035, 0.075), (0.090, 0.030, -0.060)),
}


def artistic_grade(rgb, amount=0.0, preserve_bw=False, tone=None):
    """在已套用风格的目标图上加一层艺术调色：S 曲线、分离色调、轻褪色。

    这是调色目标层，不是空间滤镜，因此仍然会进入 LUT 拟合，套用后保持一致。
    tone 非空时使用该色调方向的分离色，而不是固定的冷暗部/暖高光。
    """
    a = max(0.0, min(1.0, float(amount or 0.0)))
    if a <= 0.001:
        return clip01(rgb)
    x = rgb.astype(np.float32).copy()
    # 柔和 S 曲线，增加层次但不直接硬压高光
    smooth = x * x * (3.0 - 2.0 * x)
    x = x * (1.0 - 0.30 * a) + smooth * (0.30 * a)
    if not preserve_bw:
        l = luma(x)[..., None]
        family = TONE_DIRECTIONS.get(tone, {}).get("family") if tone else None
        pair = TONE_ART_GRADE.get(family)
        if pair:
            shadow_tone = np.array(pair[0], np.float32) * a
            high_tone = np.array(pair[1], np.float32) * a
        else:
            # 非定向模式保持 v2.77 的通用电影分离。
            shadow_tone = np.array([-0.012, 0.003, 0.030], np.float32) * a
            high_tone = np.array([0.032, 0.013, -0.022], np.float32) * a
        x = x + shadow_tone * np.power(1.0 - l, 2.0) + high_tone * np.power(l, 2.0)
        l = luma(x)[..., None]
        x = l + (x - l) * (1.0 + 0.12 * a)
    # 轻微提黑 + 褪色，避免“数码味”过重
    x = x * (1.0 - 0.035 * a) + 0.015 * a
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


def _identity_lut(size):
    ax = np.linspace(0, 1, size, dtype=np.float32)
    bb, gg, rr = np.meshgrid(ax, ax, ax, indexing="ij")
    return np.stack([rr, gg, bb], axis=-1).astype(np.float32)


def blend_lut(table, strength):
    """把一张 LUT 按 strength 与恒等 LUT 混合；strength=1 为原表。"""
    s = max(0.0, min(1.0, float(strength)))
    if s >= 0.999:
        return np.clip(table.astype(np.float32), 0, 1)
    ident = _identity_lut(table.shape[0])
    return np.clip(ident * (1.0 - s) + table.astype(np.float32) * s, 0, 1).astype(np.float32)


def compose_luts(first, second):
    """把两张 3D LUT 串联合成一张：先 first，再 second。

    这是双层 LUT 的核心：先把 first 的输出作为 second 的输入，
    在 33³ 网格上重采样成一张新的 .cube，现有 C# LUT 引擎无需改动即可套用。
    """
    if first.shape != second.shape:
        raise ValueError("compose_luts size mismatch")
    size = first.shape[0]
    grid = _identity_lut(size).reshape(-1, 1, 3)
    mid = apply_lut(grid, first).reshape(-1, 1, 3)
    out = apply_lut(mid, second).reshape(size, size, size, 3)
    return np.clip(out, 0, 1).astype(np.float32)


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

    style_mode = str(cfg.get("style_mode") or "").strip().lower()
    if style_mode not in ("fixed", "adaptive"):
        style_mode = "adaptive" if cfg.get("adaptive") is True else "fixed"
    adaptive = mode == "auto" and style_mode == "adaptive"
    try:
        seed = int(cfg.get("seed") or 0)
    except Exception:
        seed = 0
    avoid_names = cfg.get("avoid_names") or []
    if not isinstance(avoid_names, list):
        avoid_names = []
    # v2.77：色调方向只对「自动匹配 + 每图生成」生效；固定配方/参考图/文字模式忽略。
    tone_sel = _normalize_tone_dirs(cfg.get("tone_dirs"))
    tone_active = bool(tone_sel) and adaptive

    def num(key, default):
        try:
            return float(cfg.get(key, default))
        except Exception:
            return float(default)

    # 三个生成参数：风格强度放大配方，浓度控制最终 LUT 混合，艺术感加分离色调。
    style_strength = max(0.5, min(1.8, num("style_strength", 1.0)))
    density = max(0.0, min(1.0, num("density", 1.0)))
    art = max(0.0, min(1.0, num("art", 0.0)))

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
    # 双层 LUT 只作用于自动匹配；参考图和文字模式保持原有单层语义。
    double_lut = bool(cfg.get("double_lut")) and mode == "auto"
    prompt = (cfg.get("prompt") or "").strip()
    if mode == "text" and not prompt:
        return {"ok": False, "error": "请先在「风格描述」里输入想要的色调。", "code": "prompt"}
    notes = []
    flux_path = None
    flux_dir = None
    if use_flux and mode in ("text", "auto"):
        if not prompt and mode == "auto":
            if tone_active:
                # FLUX 也接收所选方向，避免 v2.77 里 AI 目标仍是随机场景建议，
                # 再把定向色调稀释成“另一种颜色”。
                prompt = "、".join(tone_sel[:4]) + "，电影感调色，明确的色调方向，主体自然"
            else:
                prompt = info["suggestions"][0]
        flux_dir = tempfile.mkdtemp(prefix="ibt_lutflux_")
        flux_path, ferr = flux_target(source_path, prompt, flux_dir, cfg.get("seed", 0))
        if flux_path:
            notes.append("已用本地 FLUX 生成调色目标，再提取色彩统计；不直接复制生成图。")
        elif ferr:
            notes.append(ferr + "；已回退到本地色彩目标。")

    candidates = []
    custom_style = None
    prompt_label = ""
    plan_targets = None
    adaptive_plans = None
    double_plans = None
    portrait_guard = False
    portrait_extra = None
    if mode == "reference":
        ref_path = (cfg.get("reference") or "").strip()
        ref = load_rgb(ref_path)
        if ref is None:
            return {"ok": False, "error": "请先选择一张参考图。", "code": "reference"}
        # 风格强度越高，参考影调迁移越充分；1.0 仍保留原图结构。
        ref_strength = max(0.55, min(1.0, 0.80 * max(0.80, style_strength)))
        target = palette_target(src, ref, ref_strength, boxes)
        target = artistic_grade(target, art)
        plans = [
            ("参考·自然", 0.72, "保留更多原图色彩，适合日常"),
            ("参考·标准", 0.90, "最接近参考图的整体色调"),
            ("参考·浓郁", 1.0, "参考风格最强，适合做风格片"),
        ]
        base_target = target
    elif mode == "text":
        if prompt_matches_known(prompt):
            names = styles_from_prompt(prompt, info["scene"], info["stats"], info["tone"])
        else:
            custom_style = boost_style(style_from_prompt(prompt), style_strength)
            prompt_label = re.sub(r"\s+", " ", prompt).strip()[:10] or "文字"
            names = []
        if flux_path:
            ref = load_rgb(flux_path)
            base_target = palette_target(src, ref, 0.82, boxes) if ref is not None else apply_style(src, STYLES["自然通透"])
            base_target = artistic_grade(base_target, art)
            plans = [
                ("AI·忠实", 0.78, "按 AI 目标提取的色调，保留原图结构"),
                ("AI·标准", 0.92, "色彩与影调更接近 AI 目标"),
                ("AI·浓郁", 1.0, "风格最明显，适合做封面"),
            ]
        elif custom_style is not None:
            # 任意文字（例如“高级灰色”）走自定义配方，三档浓度都围绕这句话。
            base_target = apply_style(src, custom_style)
            base_target = artistic_grade(base_target, art, preserve_bw=(float(custom_style.get("saturation", 1.0)) < 0.05))
            plans = [
                (prompt_label + "·柔和", 0.62, "按文字描述生成的本地色彩目标，保留更多原图"),
                (prompt_label + "·标准", 0.82, "按文字描述生成的本地色彩目标，平衡原图与风格"),
                (prompt_label + "·浓郁", 1.0, "按文字描述生成的本地色彩目标，风格最强"),
            ]
        else:
            base_target = None
            plans = []
            for name in names[:3]:
                plans.append((name, 1.0, "按文字方向生成的本地色彩目标"))
    else:  # auto
        # 自动匹配本来就是为了“出风格”；在用户艺术感基础上再加一层，
        # 避免默认 35% 时仍然太接近原图。固定配方模式保持用户原值。
        # v2.78：定向色调再额外加一点艺术层，让方向不只是“偏色”。
        auto_art = min(1.0, art + (0.30 if tone_active else 0.20))
        if adaptive:
            # v2.75：不查固定配方表；8 个美术方向各自采样强度与色相。
            # v2.77：如果选了色调方向，则在这 8 个候选槽位内按所选方向定向生成。
            if tone_active:
                adaptive_plans = tone_style_plan(info, tone_sel, seed=seed, count=8,
                                                 avoid_names=avoid_names)
            else:
                adaptive_plans = adaptive_style_plan(info, seed=seed, count=8,
                                                     avoid_names=avoid_names)
            plans = [(p["name"], 1.0, p["desc"]) for p in adaptive_plans]
            if flux_path:
                ref = load_rgb(flux_path)
                base_target = palette_target(src, ref, 0.80, boxes) if ref is not None else None
                if base_target is not None:
                    base_target = artistic_grade(base_target, auto_art)
                    plan_targets = []
                    if tone_active:
                        for p in adaptive_plans:
                            st = boost_style(p["style"], style_strength, extended=True)
                            local = artistic_grade(apply_style(src, st), auto_art,
                                                   preserve_bw=(float(st.get("saturation", 1.0)) < 0.05),
                                                   tone=p.get("tone"))
                            local = protect_adaptive_target(src, local, boxes)
                            # v2.78：定向色调必须是主体，FLUX 只提供 20% 的
                            # 纹理/明暗提示；v2.77 的 55% FLUX 会把方向拉走。
                            mixed = clip01(base_target * 0.20 + local * 0.80)
                            plan_targets.append(protect_adaptive_target(src, mixed, boxes))
                    else:
                        # 未选方向：完整保留 v2.77/v2.76 的 55/45 行为。
                        for p in adaptive_plans:
                            st = boost_style(p["style"], style_strength)
                            local = artistic_grade(apply_style(src, st), auto_art,
                                                   preserve_bw=(float(st.get("saturation", 1.0)) < 0.05))
                            local = protect_adaptive_target(src, local, boxes)
                            plan_targets.append(clip01(base_target * 0.55 + local * 0.45))
            else:
                base_target = None
        else:
            names = info["suggestions"][:8]
            if flux_path:
                ref = load_rgb(flux_path)
                base_target = palette_target(src, ref, 0.80, boxes) if ref is not None else None
                if base_target is not None:
                    base_target = artistic_grade(base_target, art)
                plans = [(name, 1.0, "AI 场景识别 + 本地 FLUX 目标 + " + name + " 方向") for name in names]
                # FLUX 只给一个目标，再与 8 个本地方向混合，仍然给出 8 个可比较的候选。
                if base_target is not None:
                    plan_targets = []
                    for name in names:
                        st = boost_style(STYLES.get(name, STYLES["自然通透"]), style_strength)
                        local = artistic_grade(apply_style(src, st), art,
                                               preserve_bw=(float(st.get("saturation", 1.0)) < 0.05))
                        plan_targets.append(clip01(base_target * 0.55 + local * 0.45))
            else:
                base_target = None
                plans = [(name, 1.0, "场景识别后自动选择的方向") for name in names]

    if double_lut and mode == "auto":
        portrait_guard = bool(info.get("scene") == "portrait" or info.get("faces", 0) > 0)
        if not portrait_guard:
            try:
                portrait_guard = float(skin_mask(src, boxes).mean()) > 0.006
            except Exception:
                portrait_guard = False
        if adaptive_plans:
            double_plans = _double_second_plans(adaptive_plans, seed=seed, portrait=portrait_guard)
        elif plans:
            double_plans = _fixed_second_plans([p[0] for p in plans], portrait=portrait_guard)
        if not double_plans:
            double_lut = False
        if portrait_guard:
            portrait_extra = portrait_shadow_mask(src)

    param_tag = "S%03d_A%03d_D%03d" % (
        int(round(style_strength * 100)), int(round(art * 100)), int(round(density * 100)))
    if adaptive:
        param_tag = "AD_" + param_tag
    for i, (name, strength, desc) in enumerate(plans[:8]):
        if plan_targets is not None and i < len(plan_targets):
            target = plan_targets[i]
        elif base_target is not None:
            target = base_target
        elif adaptive_plans is not None and i < len(adaptive_plans):
            # 每图新配方：按用户强度放大后，再套艺术调色和肤色/高光保护。
            st = boost_style(adaptive_plans[i]["style"], style_strength,
                             extended=bool(adaptive_plans[i].get("tone")))
            target = artistic_grade(apply_style(src, st), auto_art,
                                    preserve_bw=(float(st.get("saturation", 1.0)) < 0.05),
                                    tone=adaptive_plans[i].get("tone"))
            target = protect_adaptive_target(src, target, boxes)
        else:
            # 自动固定配方/文字：每个方向先按用户强度放大配方，再加艺术调色。
            st = STYLES.get(name.split("·")[-1], STYLES["自然通透"])
            st = boost_style(st, style_strength)
            target = artistic_grade(apply_style(src, st), art,
                                    preserve_bw=(float(st.get("saturation", 1.0)) < 0.05))

        use_double = bool(double_lut and double_plans and i < len(double_plans))
        if use_double:
            second = double_plans[i]
            second_name = second.get("name") or ""
            if not second_name or second_name == name:
                use_double = False

        if use_double:
            # 双层会叠加两次调色，人像皮肤比单层更容易偏蓝；主调也再收一次肤色。
            if portrait_guard:
                target = protect_adaptive_target(src, target, boxes, skin_keep=0.12,
                                                 extra_mask=portrait_extra, extra_pull=0.55)
            second_style = boost_style(second["style"], style_strength,
                                       extended=bool(second.get("tone")))
            # 第二层从主调目标继续调色，再做肤色/高光保护；两层是串联关系。
            second_art = min(1.0, art * 0.60 + (0.10 if adaptive else 0.0))
            second_target = artistic_grade(apply_style(target, second_style), second_art,
                                           preserve_bw=(float(second_style.get("saturation", 1.0)) < 0.05),
                                           tone=second.get("tone"))
            second_target = protect_adaptive_target(src, second_target, boxes, skin_keep=0.16,
                                                   extra_mask=portrait_extra, extra_pull=0.35)
            alpha = max(0.25, min(0.65, float(second.get("alpha", 0.42))))
            table_a, fit_a = fit_lut(src, target, strength=1.0, seed=17 + i * 31)
            table_b, fit_b = fit_lut(target, second_target, strength=1.0, seed=1009 + i * 37)
            table_b_eff = blend_lut(table_b, alpha)
            table = blend_lut(compose_luts(table_a, table_b_eff), density)
            target_double = apply_lut(target, table_b_eff)
            out_strength = density
            target_eff = clip01(src * (1.0 - out_strength) + target_double * out_strength)
            metrics = quality_metrics(src, target_eff, table, boxes)
            fit_meta = {
                "mode": "double",
                "primary": fit_a,
                "secondary": fit_b,
                "layer_strength": round(alpha, 2),
            }
            title = name + " + " + second_name
            desc = "双层叠加 · %s × %s（第二层 %d%%）" % (name, second_name, int(round(alpha * 100)))
        else:
            out_strength = max(0.0, min(1.0, float(strength) * density))
            table, fit_meta = fit_lut(src, target, strength=out_strength, seed=17 + i * 31)
            # 质检对准用户最终想看到的效果（含浓度混合），避免低浓度被误判为拟合差。
            target_eff = clip01(src * (1.0 - out_strength) + target * out_strength)
            metrics = quality_metrics(src, target_eff, table, boxes)
            title = name

        cube_name = safe_name("%s_%s_%s%s_%02d" % (
            base, param_tag, name.replace("·", "_"), "_2L" if use_double else "", i + 1), "AI")
        cube_path = os.path.join(out_dir, cube_name + ".cube")
        n = 1
        while os.path.exists(cube_path):
            cube_path = os.path.join(out_dir, "%s_%d.cube" % (cube_name, n))
            n += 1
        save_cube(cube_path, table, title)
        preview = preview_data_url(src, table)
        candidate = {
            "name": name,
            "path": cube_path,
            "preview": preview,
            "strength": round(out_strength, 3),
            "desc": desc,
            "fit": fit_meta,
            "quality": metrics,
            "target": "flux" if flux_path else ("reference" if mode == "reference" else ("adaptive" if adaptive else "algorithm")),
        }
        if adaptive_plans is not None and i < len(adaptive_plans):
            candidate["tone"] = adaptive_plans[i].get("tone")
        if use_double:
            candidate["double"] = True
            candidate["layers"] = [
                {"name": name, "role": "主调", "strength": 1.0, "desc": desc},
                {"name": second_name, "role": "叠加", "strength": round(alpha, 2), "desc": second.get("desc", "")},
            ]
        candidates.append(candidate)

    if flux_dir:
        shutil.rmtree(flux_dir, ignore_errors=True)
    if adaptive:
        notes.append("本次按当前图重新生成 8 个独有风格，不复用固定配方；自动匹配已额外加入艺术增强。")
    elif mode == "auto":
        notes.append("本次沿用固定 8 个风格配方，结果稳定可复现。")
    if tone_active:
        notes.append("色调方向：%s；8 个候选只在所选方向内生成，方向多时按种子取其中 8 个。" %
                     " / ".join(tone_sel))
    elif tone_sel and mode == "auto" and not adaptive:
        notes.append("当前为固定配方模式，色调方向不参与；关闭「固定 8 个风格配方」后按所选方向生成。")
    double_active = bool(double_lut and any(c.get("double") for c in candidates))
    if double_active:
        notes.append("双层 LUT：每个候选由第一层主调与第二层互补风格串联而成；第二层按约 38%–55% 浓度叠加，最终合成为一张 .cube。")
    notes.append("已应用风格强度 %d%%、滤镜浓度 %d%%、艺术感 %d%%%s。" % (
        int(round(style_strength * 100)), int(round(density * 100)), int(round(art * 100)),
        "（自动匹配另加 20% 艺术增强）" if adaptive else ""))
    return {
        "ok": True,
        "mode": mode,
        "style_mode": "adaptive" if adaptive else "fixed",
        "adaptive": bool(adaptive),
        "tone_mode": "selected" if tone_active else ("auto" if adaptive else "fixed"),
        "tone_dirs": tone_sel if tone_active else [],
        "double_lut": double_active,
        "seed": seed,
        "scene": info["scene"],
        "scene_scores": info["scene_scores"],
        "stats": info["stats"],
        "tone": info["tone"],
        "faces": info["faces"],
        "suggestions": info["suggestions"],
        "source": source_path,
        "source_name": os.path.basename(source_path),
        "use_flux": bool(flux_path),
        "params": {"style": round(style_strength, 3), "density": round(density, 3), "art": round(art, 3)},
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
