"""预览帧软件清晰化：降噪、局部对比度(CLAHE)、USM 锐化。

只作用于网页预览与快照的 JPEG 帧；录制链路走原始帧，不经过本模块，
Anomaly_D 检测链路亦不受影响。开关默认关闭时原样透传帧字节。
"""

import cv2
import numpy as np

DEFAULTS = {
    "enabled": False,
    "denoise": 0.0,   # 双边滤波 sigma 系数，0=关闭；典型 1~3
    "clahe": 0.0,     # CLAHE clipLimit，0=关闭；典型 1~3
    "sharpen": 0.0,   # USM 强度，0=关闭；典型 0.3~1.0
}


def clamp_config(payload):
    """把网页传入的配置夹进合法范围，返回完整配置字典。"""
    cfg = dict(DEFAULTS)
    if not isinstance(payload, dict):
        return cfg
    cfg["enabled"] = bool(payload.get("enabled", cfg["enabled"]))
    for key, hi in (("denoise", 3.0), ("clahe", 5.0), ("sharpen", 2.0)):
        try:
            val = float(payload.get(key, cfg[key]))
        except (TypeError, ValueError):
            val = cfg[key]
        cfg[key] = round(max(0.0, min(hi, val)), 2)
    return cfg


def enhance_jpeg(frame, cfg):
    """对单帧 JPEG 字节做清晰化，返回新的 JPEG 字节；不生效时原样返回。"""
    if not frame or not cfg or not cfg.get("enabled"):
        return frame
    denoise = cfg.get("denoise", 0.0)
    clahe = cfg.get("clahe", 0.0)
    sharpen = cfg.get("sharpen", 0.0)
    if denoise <= 0 and clahe <= 0 and sharpen <= 0:
        return frame

    img = cv2.imdecode(np.frombuffer(frame, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return frame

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

    ok, out = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 92])
    return out.tobytes() if ok else frame
