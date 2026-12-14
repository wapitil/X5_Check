"""预览帧裁剪与软件清晰化：ROI 裁剪、降噪、局部对比度(CLAHE)、USM 锐化。

只作用于网页预览与快照的 JPEG 帧；录制链路走原始帧，不经过本模块，
Anomaly_D 检测链路亦不受影响。增强开关默认关闭时原样透传；裁剪始终生效。
"""

import cv2
import numpy as np

DEFAULTS = {
    "enabled": False,
    "denoise": 0.0,   # 双边滤波 sigma 系数，0=关闭；典型 1~3
    "clahe": 0.0,     # CLAHE clipLimit，0=关闭；典型 1~3
    "sharpen": 0.0,   # USM 强度，0=关闭；典型 0.3~1.0
    "grayscale": False,
}

# 网页档位按钮与同帧对比共用同一套参数，避免前后端口径不一致
PRESETS = {
    "off":    {"label": "原图", "cfg": {"enabled": False, "denoise": 0.0, "clahe": 0.0, "sharpen": 0.0}},
    "light":  {"label": "轻度", "cfg": {"enabled": True, "denoise": 0.4, "clahe": 0.8, "sharpen": 0.4}},
    "medium": {"label": "中度", "cfg": {"enabled": True, "denoise": 0.6, "clahe": 1.6, "sharpen": 0.8}},
    "strong": {"label": "强",   "cfg": {"enabled": True, "denoise": 0.8, "clahe": 2.6, "sharpen": 1.3}},
    "mono":   {"label": "黑白", "cfg": {"enabled": True, "denoise": 0.0, "clahe": 0.0, "sharpen": 0.0, "grayscale": True}},
}


def clamp_config(payload):
    """把网页传入的配置夹进合法范围，返回完整配置字典。"""
    cfg = dict(DEFAULTS)
    if not isinstance(payload, dict):
        return cfg
    cfg["enabled"] = bool(payload.get("enabled", cfg["enabled"]))
    cfg["grayscale"] = bool(payload.get("grayscale", cfg["grayscale"]))
    for key, hi in (("denoise", 3.0), ("clahe", 5.0), ("sharpen", 2.0)):
        try:
            val = float(payload.get(key, cfg[key]))
        except (TypeError, ValueError):
            val = cfg[key]
        cfg[key] = round(max(0.0, min(hi, val)), 2)
    return cfg


def enhance_image(img, cfg):
    """对 BGR 图像做清晰化，返回新图像；未启用或参数全零时返回原图。"""
    if img is None or not cfg or not cfg.get("enabled"):
        return img
    denoise = cfg.get("denoise", 0.0)
    clahe = cfg.get("clahe", 0.0)
    sharpen = cfg.get("sharpen", 0.0)
    if denoise <= 0 and clahe <= 0 and sharpen <= 0 and not cfg.get("grayscale"):
        return img

    if denoise > 0:
        sigma = denoise * 8.0
        img = cv2.bilateralFilter(img, 3, sigma, sigma)

    if clahe > 0:
        lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
        l, a, b = cv2.split(lab)
        l = cv2.createCLAHE(clipLimit=clahe, tileGridSize=(8, 8)).apply(l)
        img = cv2.cvtColor(cv2.merge((l, a, b)), cv2.COLOR_LAB2BGR)

    if sharpen > 0:
        blur = cv2.GaussianBlur(img, (0, 0), 1.0)
        img = cv2.addWeighted(img, 1.0 + sharpen, blur, -sharpen, 0)

    if cfg.get("grayscale"):
        img = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)

    return img


def encode_jpeg(img, quality=92):
    """把 BGR 图像编码成 JPEG 字节；失败返回 None。"""
    if img is None:
        return None
    ok, out = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, quality])
    return out.tobytes() if ok else None


# 预览 ROI：裁掉上下无法利用的过曝光带，只保留中间有效网面。
# 归一化比例，左右保留全宽；按实际帧尺寸换算，不改相机取流分辨率。
PREVIEW_ROI = {"top": 0.12, "bottom": 0.86, "left": 0.0, "right": 1.0}


def crop_jpeg(frame, roi=None):
    """按归一化 ROI 裁剪单帧 JPEG，保留原始像素不缩放；不生效时原样返回。

    裁剪只作用于网页预览与快照，始终生效，与清晰度增强开关相互独立。
    录制与检测链路不走本函数，仍使用完整原始帧。
    """
    if not frame:
        return frame
    roi = roi if roi is not None else PREVIEW_ROI
    top, bottom = roi.get("top", 0.0), roi.get("bottom", 1.0)
    left, right = roi.get("left", 0.0), roi.get("right", 1.0)
    if top <= 0 and bottom >= 1 and left <= 0 and right >= 1:
        return frame
    img = cv2.imdecode(np.frombuffer(frame, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return frame
    h, w = img.shape[:2]
    y0, y1 = max(0, int(h * top)), min(h, int(h * bottom))
    x0, x1 = max(0, int(w * left)), min(w, int(w * right))
    if y1 <= y0 or x1 <= x0:
        return frame
    out = encode_jpeg(img[y0:y1, x0:x1])
    return out if out else frame


def enhance_jpeg(frame, cfg):
    """对单帧 JPEG 字节做清晰化，返回新的 JPEG 字节；不生效时原样返回。"""
    if not frame or not cfg or not cfg.get("enabled"):
        return frame
    if (cfg.get("denoise", 0.0) <= 0 and cfg.get("clahe", 0.0) <= 0
            and cfg.get("sharpen", 0.0) <= 0 and not cfg.get("grayscale")):
        return frame

    img = cv2.imdecode(np.frombuffer(frame, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return frame

    out = encode_jpeg(enhance_image(img, cfg))
    return out if out else frame
