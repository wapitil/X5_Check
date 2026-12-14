"""现场门户入口：页面路由、硬件自检、相机与录像。"""

import argparse
import base64
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import cv2
import numpy as np
from flask import Flask, Response, jsonify, redirect, render_template, request
from hashlib import sha256

TOOLS_DIR = Path(__file__).resolve().parent / "tools"
REPO_ROOT = TOOLS_DIR.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from tools.camera import (  # noqa: E402
    FALLBACK_MODE,
    RawMjpegStream,
    apply_controls_subset,
    clamp_ctrl,
    ctrl_ranges,
    mjpg_modes,
    pick_mode,
    read_ctrl,
    run_v4l2,
    set_ctrl,
)
from tools.enhance import (  # noqa: E402
    DEFAULTS as ENHANCE_DEFAULTS,
    PRESETS as ENHANCE_PRESETS,
    clamp_config,
    PREVIEW_ROI,
    crop_jpeg,
    encode_jpeg,
    enhance_image,
    enhance_jpeg,
)
from tools.network import IFACE_DEFAULT, NetworkManager, net_state  # noqa: E402
from tools.progress import (  # noqa: E402
    PROGRESS_FILE, STEPS, load_progress, mark_done, remember_camera_device,
    reset_progress, step_name,
)
from tools.selfcheck import SelfCheck  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("PORTAL")

app = Flask(__name__, template_folder=str(TOOLS_DIR / "templates"))
checker = SelfCheck()
network = NetworkManager()

@app.get("/api/net/status")
def api_net_status():
    return jsonify(net_state(IFACE))


@app.get("/api/net/apply/result")
def api_net_apply_result():
    return jsonify({"busy": network.job["busy"], "result": network.job["result"]})


@app.post("/api/net/static")
def api_net_static():
    data, status = network.apply_static(request.get_json(silent=True) or {}, IFACE, HOSTNAME, PORT)
    return jsonify(data), status


@app.post("/api/net/dhcp")
def api_net_dhcp():
    data, status = network.apply_dhcp(IFACE)
    return jsonify(data), status


# ---------------- 相机（复用 camera.py，独占一把锁） ----------------
# 网页可选清晰度档位；默认 1080p
QUALITY_SIZES = {"1080p": (1920, 1080), "2592x1944": (2592, 1944)}
_quality = "2592x1944"

# 软件清晰化配置；默认关闭，只作用于预览与快照
_enhance = dict(ENHANCE_DEFAULTS)

_cam_lock = threading.Lock()
_stream = None
_device = None


def scan_devices():
    """每次扫描当前可用的 MJPG 相机，不依赖上一次记录的设备路径。"""
    out, base = [], "/dev/v4l/by-path"
    if os.path.isdir(base):
        for name in sorted(os.listdir(base)):
            if "video-index0" in name:
                path = os.path.join(base, name)
                if not os.path.exists(path) or not mjpg_modes(path):
                    continue
                m = re.search(r"usb-\d+:([0-9.]+):", name)
                dev = os.path.basename(os.path.realpath(path))
                out.append({"path": path, "label": f"USB {m.group(1) if m else ''} [{dev}]"})
    seen = {os.path.realpath(d["path"]) for d in out}
    for name in sorted(os.listdir("/dev")):
        if name.startswith("video") and name[5:].isdigit():
            path = f"/dev/{name}"
            if path not in seen and mjpg_modes(path):
                out.append({"path": path, "label": f"节点 [{name}]"})
    return out


def restore_auto_exposure(device):
    """尝试自动曝光档位，并读取确认。"""
    for value in (3, 0):
        try:
            run_v4l2(device, ["-c", f"auto_exposure={value}"])
        except (RuntimeError, subprocess.SubprocessError, OSError):
            continue
        if read_ctrl(device, "auto_exposure") == value:
            return value
    return None


def open_stream(device, target_size=None, exposure_values=None, auto_exposure=False):
    global _stream, _device
    if exposure_values is None and not auto_exposure and read_ctrl(device, "auto_exposure") == 1:
        exposure_values = {name: value for name in EXPOSURE_CTRLS
                           if (value := read_ctrl(device, name)) is not None}
    close_stream()
    mode = pick_mode(device, target_size) if device else dict(FALLBACK_MODE)
    stream = RawMjpegStream(device, mode["width"], mode["height"], mode["fps"])

    def prepare():
        # 设置格式后、启动取流前写控制项，避免格式切换重置曝光。
        apply_controls_subset(device, ("white_balance_automatic",
                                       "white_balance_temperature"))
        if auto_exposure:
            if restore_auto_exposure(device) is None:
                raise RuntimeError("无法切换自动曝光")
        elif exposure_values is not None:
            run_v4l2(device, ["-c", "auto_exposure=1"])
            for name, value in exposure_values.items():
                run_v4l2(device, ["-c", f"{name}={value}"])

    stream.configure(
        mode["width"], mode["height"], mode["fps"],
        prepare=prepare,
    )
    _stream, _device = stream, device
    return stream


def close_stream():
    global _stream
    if _stream is not None:
        _stream.stop()
        _stream = None


# ---------------- 路由：页面与进度 ----------------
BUILD = sha256(
    Path(__file__).read_bytes()
    + (TOOLS_DIR / 'templates' / 'portal.html').read_bytes()
    + (TOOLS_DIR / 'templates' / 'mesh.html').read_bytes()
).hexdigest()[:12]


@app.after_request
def page_headers(response):
    if request.path in ('/', '/portal', '/portal/', '/mesh', '/mesh/', '/api/version',
                        '/api/progress', '/api/camera/status', '/api/camera/mesh'):
        response.headers['Cache-Control'] = 'no-store, max-age=0'
        response.headers['X-X5-Build'] = BUILD
    return response


@app.get('/')
def index():
    return render_template('portal.html', hostname=HOSTNAME, port=PORT, build=BUILD,
                           preview_roi=PREVIEW_ROI)


@app.get('/mesh', strict_slashes=False)
def mesh():
    return render_template('mesh.html', hostname=HOSTNAME, build=BUILD)


@app.get('/portal', strict_slashes=False)
def portal():
    return redirect('/')


@app.get('/api/version')
def version():
    return jsonify(build=BUILD, pid=os.getpid(), recording=_rec['active'])


@app.get("/api/progress")
def api_progress():
    p = load_progress()
    return jsonify({**p, "names": {s: step_name(s) for s in STEPS},
                    "selfcheck": checker.snapshot(),
                    "net": net_state(IFACE)})


@app.post("/api/progress/reset")
def api_progress_reset():
    with _cam_lock:
        if _rec["active"]:
            return jsonify({"ok": False, "error": "正在录制，请先停止录制再重置"}), 409
        close_stream()
    return jsonify(reset_progress())


# ---------------- ① 自检 ----------------
@app.post("/api/selfcheck/start")
def api_selfcheck_start():
    ok, msg = checker.start()
    return jsonify({"ok": ok, "msg": msg})


@app.get("/api/selfcheck/status")
def api_selfcheck_status():
    return jsonify(checker.snapshot())


@app.post("/api/selfcheck/confirm")
def api_selfcheck_confirm():
    payload = request.get_json(silent=True) or {}
    ok, msg = checker.confirm(str(payload.get("id") or ""), bool(payload.get("ok")))
    return jsonify({"ok": ok, "msg": msg})


@app.post("/api/selfcheck/finish")
def api_selfcheck_finish():
    """通过所有自检项后保存进度。"""
    snap = checker.snapshot()
    if not snap["done"] or not snap["ok"]:
        return jsonify({"ok": False, "error": "自检还没全部通过", "snapshot": snap}), 409
    mark_done("selfcheck", f"全部 {snap['total']} 项通过")
    return jsonify({"ok": True})


# ---------------- ② 装镜头看画面 ----------------
@app.get("/api/camera/devices")
def api_camera_devices():
    return jsonify({"ok": True, "devices": scan_devices()})


@app.post("/api/camera/start")
def api_camera_start():
    payload = request.get_json(silent=True) or {}
    device = str(payload.get("path") or "")
    if not device or device not in {item["path"] for item in scan_devices()}:
        return jsonify({"ok": False, "error": "摄像头已断开或不支持 MJPG，请重新检测"}), 400
    with _cam_lock:
        if _rec["active"] and device != _device:
            return jsonify({"ok": False, "error": "正在录制，不能切换摄像头"}), 409
        if _stream is not None and _stream.running and device == _device:
            return jsonify({"ok": True, "device": device, "msg": "预览已开"})
        try:
            open_stream(device, target_size=QUALITY_SIZES.get(_quality))
        except (RuntimeError, subprocess.SubprocessError, OSError) as error:
            return jsonify({"ok": False, "error": f"打开设备失败: {error}"})
    remember_camera_device(device)
    return jsonify({"ok": True, "device": device, "msg": "预览已开"})


@app.post("/api/camera/stop")
def api_camera_stop():
    with _cam_lock:
        _stop_recording()  # 预览停了录制也没意义，自动收尾
        close_stream()
    return jsonify({"ok": True})


@app.post("/api/camera/quality")
def api_camera_quality():
    global _quality
    payload = request.get_json(silent=True) or {}
    key = str(payload.get("quality") or "")
    if key not in QUALITY_SIZES:
        return jsonify({"ok": False, "error": "未知清晰度"}), 400
    with _cam_lock:
        if _rec["active"]:
            return jsonify({"ok": False, "error": "正在录制，请先停止录制再切换清晰度"}), 409
        target = QUALITY_SIZES[key]
        if _stream is not None and _device:
            try:
                open_stream(_device, target_size=target)
            except (RuntimeError, subprocess.SubprocessError, OSError) as error:
                return jsonify({"ok": False, "error": f"切换清晰度失败: {error}"})
        _quality = key
    return jsonify({"ok": True, "quality": key, "msg": "清晰度已切换"})


@app.get("/api/camera/enhance")
def api_camera_enhance_get():
    return jsonify({
        "ok": True,
        "enhance": dict(_enhance),
        "defaults": ENHANCE_DEFAULTS,
        "presets": {k: v["cfg"] for k, v in ENHANCE_PRESETS.items()},
        "labels": {k: v["label"] for k, v in ENHANCE_PRESETS.items()},
    })


@app.post("/api/camera/enhance")
def api_camera_enhance_set():
    global _enhance
    payload = request.get_json(silent=True) or {}
    _enhance = clamp_config(payload)
    return jsonify({"ok": True, "enhance": dict(_enhance)})


@app.get("/api/camera/sharpness")
def api_camera_sharpness_get():
    device, err, code = _pick_camera_or_error()
    if err:
        return err, code
    lo, hi, step = ctrl_ranges(device).get("sharpness", (None, None, None))
    return jsonify({"ok": True, "value": read_ctrl(device, "sharpness"),
                    "min": lo, "max": hi, "step": step or 1})


@app.post("/api/camera/sharpness")
def api_camera_sharpness_set():
    """停流写入相机锐度，再恢复预览；录制中禁止。"""
    payload = request.get_json(silent=True) or {}
    device, err, code = _pick_camera_or_error()
    if err:
        return err, code
    try:
        want = int(payload.get("value"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "锐度值无效"}), 400
    with _cam_lock:
        if _rec["active"]:
            return jsonify({"ok": False, "error": "正在录制，请先停止录制再调锐度"}), 409
        was_running = _stream is not None
        close_stream()
        set_ctrl(device, "sharpness", clamp_ctrl(want, ctrl_ranges(device).get("sharpness")))
        if was_running:
            try:
                open_stream(device, target_size=QUALITY_SIZES.get(_quality))
            except (RuntimeError, subprocess.SubprocessError, OSError) as error:
                return jsonify({"ok": False, "error": f"重开预览失败: {error}"})
    value = read_ctrl(device, "sharpness")
    return jsonify({"ok": True, "value": value, "msg": "锐度已写入"})


@app.get("/api/camera/status")
def api_camera_status():
    stream = _stream
    if stream is None:
        return jsonify({"running": False, "device": _device, "quality": _quality})
    return jsonify({"running": stream.running, "device": _device,
                    "quality": _quality, **stream.status()})


@app.post("/api/camera/snapshot")
def api_camera_snapshot():
    stream = _stream
    if stream is None:
        return jsonify({"ok": False, "error": "先开预览"})
    frame = stream.snapshot()
    if frame is None:
        return jsonify({"ok": False, "error": "相机还没出图"})
    frame = crop_jpeg(frame)
    frame = enhance_jpeg(frame, _enhance)
    b64 = base64.b64encode(frame).decode()
    return jsonify({"ok": True, "image": f"data:image/jpeg;base64,{b64}"})


# ---- 同帧对比：抓一帧，按各档位生成缩略图与 1:1 细节图 ----
_last_shot = None          # 最近一次对比用的原始帧，移动裁剪位置时复用同一帧
_last_compare = None       # 最近一次对比结果，只换细节块时保留缩略图
CROP_DEFAULT = 640
CROP_MIN = 120         # 框得越小放得越大，下限按源图像素算
CROP_MAX = 1400
STILL_WIDTH = 1600     # 冻结帧宽度，供页面在上面框选
METRIC_WIDTH = 640     # 亮度/清晰度指标的采样宽度


def _data_url(jpeg):
    return "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()


def _crop_at(img, cx, cy, size):
    """按归一化中心裁一块正方形，不缩放，保留原始像素。"""
    height, width = img.shape[:2]
    size = int(max(1, min(size, height, width)))
    left = int(round(cx * width - size / 2.0))
    top = int(round(cy * height - size / 2.0))
    left = max(0, min(width - size, left))
    top = max(0, min(height - size, top))
    return img[top:top + size, left:left + size], left, top, size


def _scaled(img, target_width):
    """把图缩到指定宽度，用于页面上显示的冻结帧。"""
    height, width = img.shape[:2]
    if width <= target_width:
        return img
    scale = target_width / float(width)
    return cv2.resize(img, (target_width, int(round(height * scale))),
                      interpolation=cv2.INTER_AREA)


def _box_of(left, top, size, width, height):
    return {"x": left, "y": top, "size": size, "width": width, "height": height,
            "cx": round(left / float(width), 4), "cy": round(top / float(height), 4)}


def _crop_variants(img, cx, cy, size=CROP_DEFAULT):
    """各档位在同一位置裁 1:1 细节块，返回 (裁剪框, {档位: data URL})。"""
    crops, box = {}, None
    height, width = img.shape[:2]
    for key, meta in ENHANCE_PRESETS.items():
        patch, left, top, side = _crop_at(enhance_image(img, meta["cfg"]), cx, cy, size)
        crops[key] = _data_url(encode_jpeg(patch, 92))
        box = _box_of(left, top, side, width, height)
    return box, crops


def _compare_payload(frame):
    """同一帧跑各档位，返回缩略图 + 1:1 细节图，供网页并排比较。"""
    img = cv2.imdecode(np.frombuffer(frame, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return None
    height, width = img.shape[:2]
    variants, box = [], None
    for key, meta in ENHANCE_PRESETS.items():
        out = enhance_image(img, meta["cfg"])          # 每档只处理一次
        patch, left, top, size = _crop_at(out, 0.5, 0.5, CROP_DEFAULT)
        box = _box_of(left, top, size, width, height)
        variants.append({
            "key": key,
            "label": meta["label"],
            "crop": _data_url(encode_jpeg(patch, 92)),
            "cfg": meta["cfg"],
        })
    return {"ok": True, "frame": {"width": width, "height": height},
            "still": _data_url(encode_jpeg(_scaled(img, STILL_WIDTH), 85)),
            "crop": box, "variants": variants, "current": dict(_enhance),
            "time": time.strftime("%H:%M:%S")}


_MESH_WINDOW = np.outer(np.hanning(192), np.hanning(192)).astype(np.float32)
_MESH_SCALE = 2.0 / float(_MESH_WINDOW.sum())


def _mesh_zone(patch):
    # 原尺寸加窗频谱：竖丝沿 x 方向重复，横丝沿 y 方向重复。
    mean = float(patch.mean())
    signal = (patch.astype(np.float32) - mean) * _MESH_WINDOW
    spectrum = cv2.dft(signal, flags=cv2.DFT_COMPLEX_OUTPUT)
    power = np.fft.fftshift(cv2.magnitude(spectrum[:, :, 0], spectrum[:, :, 1]))
    # 覆盖当前网面约 5–13 像素的周期，允许小角度旋转。
    vertical = float(power[87:106, 111:135].max()) * _MESH_SCALE
    horizontal = float(power[111:135, 87:106].max()) * _MESH_SCALE
    return [round(vertical, 2), round(horizontal, 2), round(mean, 1)]


@app.get("/api/camera/mesh")
def api_camera_mesh():
    stream = _stream
    if stream is None or not stream.running:
        return jsonify(ok=False, error="预览未开", stopped=True), 409
    sequence, frame = stream.next_frame(timeout=0.3)
    if not frame:
        return jsonify(ok=False, error="等待相机出图"), 409
    gray = cv2.imdecode(np.frombuffer(frame, np.uint8), cv2.IMREAD_GRAYSCALE)
    if gray is None:
        return jsonify(ok=False, error="相机帧解码失败"), 502
    height, width = gray.shape
    roi = PREVIEW_ROI
    view = gray[int(height * roi['top']):int(height * roi['bottom']),
                int(width * roi['left']):int(width * roi['right'])]
    h, w = view.shape
    if min(h, w) < 576:
        return jsonify(ok=False, error="请在完整设置中选择 2592×1944"), 409
    zones, patches = [], []
    for row in range(3):
        y = (2 * row + 1) * h // 6
        for col in range(3):
            x = (2 * col + 1) * w // 6
            patch = view[y-96:y+96, x-96:x+96]
            zones.append(_mesh_zone(patch))
            patches.append(patch)
    if request.args.get('mode') == 'detail':
        mosaic = np.vstack([np.hstack(patches[i:i+3]) for i in (0, 3, 6)])
        jpeg = encode_jpeg(mosaic, 92)
    else:
        jpeg = encode_jpeg(_scaled(view, 1280), 85)
    if not jpeg or stream is not _stream or not stream.running:
        return jsonify(ok=False, error="采集状态变化，等待下一帧"), 409
    response = Response(jpeg, mimetype="image/jpeg")
    response.headers["X-Mesh"] = json.dumps(dict(
        device=stream.device, size=[width, height], sequence=sequence, zones=zones
    ), separators=(",", ":"))
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/api/camera/metrics")
def api_camera_metrics():
    """装镜头用的实时指标：亮度、过曝/欠曝占比、清晰度、当前曝光与增益。"""
    stream = _stream
    if stream is None or not stream.running:
        return jsonify({"ok": False, "error": "预览未开"}), 409
    frame = stream.snapshot()
    if frame is None:
        return jsonify({"ok": False, "error": "相机还没出图"}), 409
    gray = cv2.imdecode(np.frombuffer(frame, np.uint8), cv2.IMREAD_GRAYSCALE)
    if gray is None:
        return jsonify({"ok": False, "error": "解码失败"}), 500

    # 统一缩到固定宽度再算，指标与分辨率无关，代价也低
    height, width = gray.shape[:2]
    small = cv2.resize(gray, (METRIC_WIDTH, max(1, int(height * METRIC_WIDTH / float(width)))),
                       interpolation=cv2.INTER_AREA)
    stats = stream.status()
    return jsonify({
        "ok": True,
        "width": stats.get("width") or width,
        "height": stats.get("height") or height,
        "fps": round(stats.get("received_fps") or 0.0, 1),
        "brightness": round(float(small.mean()), 1),
        "over": round(float((small >= 250).mean() * 100), 1),
        "under": round(float((small <= 5).mean() * 100), 1),
        "focus": round(float(cv2.Laplacian(small, cv2.CV_64F).var()), 1),
        "exposure": read_ctrl(_device, "exposure_time_absolute") if _device else None,
        "gain": read_ctrl(_device, "gain") if _device else None,
    })


@app.post("/api/camera/compare")
def api_camera_compare():
    """抓一帧做多档位对比；录制中也可用，只读不写相机参数。"""
    global _last_shot, _last_compare
    stream = _stream
    if stream is None or not stream.running:
        return jsonify({"ok": False, "error": "先开预览"}), 409
    frame = stream.snapshot()
    if frame is None:
        return jsonify({"ok": False, "error": "相机还没出图"}), 409
    payload = _compare_payload(frame)
    if payload is None:
        return jsonify({"ok": False, "error": "取图解码失败"}), 500
    _last_shot, _last_compare = frame, payload
    return jsonify(payload)


@app.post("/api/camera/compare/crop")
def api_camera_compare_crop():
    """把 1:1 细节窗口移到页面框选的位置，复用上一次的帧与缩略图。"""
    global _last_compare
    frame, base = _last_shot, _last_compare
    if frame is None or base is None:
        return jsonify({"ok": False, "error": "先拍一张对比"}), 409
    payload = request.get_json(silent=True) or {}
    try:
        cx = max(0.0, min(1.0, float(payload.get("cx", 0.5))))
        cy = max(0.0, min(1.0, float(payload.get("cy", 0.5))))
    except (TypeError, ValueError):
        cx = cy = 0.5
    try:
        size = int(payload.get("size", CROP_DEFAULT))
    except (TypeError, ValueError):
        size = CROP_DEFAULT
    size = max(CROP_MIN, min(CROP_MAX, size))
    img = cv2.imdecode(np.frombuffer(frame, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return jsonify({"ok": False, "error": "取图解码失败"}), 500
    box, crops = _crop_variants(img, cx, cy, size)
    data = dict(base)
    data["crop"] = box
    data["variants"] = [dict(v, crop=crops.get(v["key"], v["crop"])) for v in base["variants"]]
    _last_compare = data
    return jsonify(data)


@app.get("/video_feed")
def video_feed():
    full = request.args.get('detail') != '0'
    single = request.args.get('single') == '1'

    def frames():
        sequence = 0
        stream = _stream
        while stream is not None and stream is _stream and stream.running:
            started = time.monotonic()
            seq, frame = stream.next_frame(sequence)
            if not frame or seq <= sequence:
                if single:
                    return
                continue
            sequence = seq
            cfg = _enhance
            if not full or cfg.get('enabled'):
                img = cv2.imdecode(np.frombuffer(frame, np.uint8), cv2.IMREAD_COLOR)
                if img is None:
                    continue
                if not full:
                    h, w = img.shape[:2]
                    roi = PREVIEW_ROI
                    img = _scaled(img[int(h * roi['top']):int(h * roi['bottom']),
                                      int(w * roi['left']):int(w * roi['right'])], 800)
                frame = encode_jpeg(enhance_image(img, cfg), 97 if full else 65)
            if not frame or stream is not _stream:
                break
            if single:
                yield frame
                return
            yield (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                   + str(len(frame)).encode() + b"\r\n\r\n" + frame + b"\r\n")
            # 限制远程预览带宽，等待后直接取最新帧，不补发中间帧。
            time.sleep(max(0.0, 0.125 - (time.monotonic() - started)))

    if single:
        jpeg = next(frames(), None)
        resp = Response(jpeg, status=200 if jpeg else 503, mimetype='image/jpeg')
    else:
        resp = Response(frames(), mimetype="multipart/x-mixed-replace; boundary=frame")
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


@app.post("/api/camera/finish")
def api_camera_finish():
    if _stream is None or not _stream.running:
        return jsonify({"ok": False, "error": "先开预览确认画面"})
    mark_done("camera", f"镜头画面已确认（{_device}）")
    return jsonify({"ok": True})


# ---------------- 录像与转码 ----------------
_video_dir = REPO_ROOT / "video"
_video_dir.mkdir(exist_ok=True)
_rec = {"active": False, "proc": None, "thread": None, "file": "", "started": 0.0,
        "error": ""}

_transcode_job = {"running": False, "input": "", "output": "", "error": "",
                  "deleted_original": False}

# 录完是否自动转码；关闭时只保留原始录像，需要转码时手动跑 decode.py
AUTO_TRANSCODE = False


def _pick_device():
    """录制/调曝光：预览正在用的相机优先，否则自动取当前扫描到的第一台。"""
    if _stream is not None and _stream.running:
        return _device
    devices = scan_devices()
    return devices[0]["path"] if devices else ""


def _video_probe_ok(path):
    """用 ffprobe 确认录制文件可解析（moov 已写入、有有效画面尺寸）。"""
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", str(path)],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        return False
    try:
        w, h = r.stdout.strip().split("x")
        return int(w) > 0 and int(h) > 0
    except (ValueError, AttributeError):
        return False


def _start_transcode(input_file):
    """停录后直接转码；转码没结束前不允许开新录制。"""
    output = Path(input_file).with_name(Path(input_file).stem + "_h264.mp4")

    _transcode_job.update(running=True, input=Path(input_file).name,
                          output=output.name, error="", deleted_original=False)

    def _run():
        try:
            r = subprocess.run(
                [sys.executable, str(TOOLS_DIR / "transcode_hw.py"),
                 input_file, str(output)],
                capture_output=True, text=True, timeout=3600,
            )
            if r.returncode != 0:
                tail = ((r.stderr or "") + (r.stdout or "")).strip()[-400:]
                _transcode_job["error"] = tail or f"退出码 {r.returncode}"
            elif not output.exists() or output.stat().st_size == 0:
                _transcode_job["error"] = "转码没生成有效文件，原件已保留"
            else:
                try:
                    Path(input_file).unlink(missing_ok=True)
                    _transcode_job["deleted_original"] = True
                except OSError as error:
                    log.warning("删录制原件失败 %s: %s", input_file, error)
        except Exception as error:
            _transcode_job["error"] = str(error)
        finally:
            _transcode_job["running"] = False

    threading.Thread(target=_run, daemon=True).start()


def _recording_loop(proc):
    """将当前预览流的帧写入 ffmpeg，换流时重置帧序号。"""
    last_seq, last_stream = 0, None
    while _rec["active"]:
        stream = _stream
        if stream is None or not stream.running:
            time.sleep(0.05)
            continue
        if stream is not last_stream:
            last_stream, last_seq = stream, 0
        seq, frame = stream.next_frame(last_seq, timeout=0.5)
        if frame is None or seq <= last_seq:
            continue
        last_seq = seq
        try:
            proc.stdin.write(frame)
            proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            break


def _stop_recording():
    """关掉录制；是否转码由 AUTO_TRANSCODE 决定。调用方需持有 _cam_lock。"""
    if not _rec["active"]:
        return None
    _rec["active"] = False
    thread, proc = _rec["thread"], _rec["proc"]
    if thread is not None:
        thread.join(timeout=2)
    if proc is not None:
        try:
            if proc.stdin is not None:
                proc.stdin.close()  # EOF → ffmpeg 正常收尾写 MP4 索引
        except (BrokenPipeError, OSError):
            pass
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            log.warning("ffmpeg 收尾超时，录制文件可能不完整: %s", _rec["file"])
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    _rec["proc"] = _rec["thread"] = None
    input_file = _rec["file"]
    if (proc is None or proc.returncode != 0
            or not Path(input_file).is_file() or not Path(input_file).stat().st_size
            or not _video_probe_ok(input_file)):
        _rec["error"] = "录像文件不完整，原件已保留"
        log.error("%s: %s (ffmpeg=%s)", _rec["error"], input_file,
                  proc.returncode if proc else "未启动")
        return input_file
    _rec["error"] = ""
    if AUTO_TRANSCODE:
        _start_transcode(input_file)
    return input_file


@app.post("/api/rec/start")
def api_rec_start():
    with _cam_lock:
        if _rec["active"]:
            return jsonify({"ok": False, "error": "已经在录制中"}), 409
        if _transcode_job["running"]:
            return jsonify({"ok": False, "error": "转码中，等转完再录"}), 409
        stream = _stream
        expected = (request.get_json(silent=True) or {}).get('source')
        if expected is not None and (not stream or not stream.running or
                                     expected != [stream.device, stream.width, stream.height]):
            return jsonify(ok=False, error='录像源已变化，请重新确认后开录'), 409
        if stream is None or not stream.running:
            device = _pick_device()
            if not device:
                return jsonify({"ok": False, "error": "没找到可用的摄像头"}), 400
            try:
                stream = open_stream(device)  # 没开预览就自动开，画面照常显示
            except (RuntimeError, subprocess.SubprocessError, OSError) as error:
                return jsonify({"ok": False, "error": f"打开预览失败: {error}"})
        # 时间戳冲突时递增序号，绝不覆盖既有录像或转码成品。
        stem = time.strftime('%Y%m%d_%H%M%S')
        out = _video_dir / f"{stem}.mp4"
        suffix = 2
        while out.exists() or out.with_name(out.stem + "_h264.mp4").exists():
            out = _video_dir / f"{stem}_{suffix}.mp4"
            suffix += 1
        cmd = [
            "ffmpeg", "-n", "-loglevel", "error",
            "-f", "mjpeg", "-framerate", f"{stream.fps:g}",
            "-i", "pipe:0", "-c:v", "copy", str(out),
        ]
        try:
            proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except OSError as error:
            return jsonify({"ok": False, "error": f"ffmpeg 启动失败: {error}"})
        _rec.update(active=True, proc=proc, file=str(out), started=time.time(), error="")
        _transcode_job.update(running=False, input="", output="", error="",
                              deleted_original=False)
        thread = threading.Thread(target=_recording_loop, args=(proc,), daemon=True)
        _rec["thread"] = thread
        thread.start()
        return jsonify({"ok": True, "file": out.name,
                        "msg": f"一边看一边录中：{stream.width}x{stream.height}@{stream.fps}fps"})


@app.post("/api/rec/stop")
def api_rec_stop():
    with _cam_lock:
        input_file = _stop_recording()
    if input_file is None:
        return jsonify({"ok": False, "error": "没有在录制"}), 400
    if _rec["error"]:
        return jsonify({"ok": False, "file": os.path.basename(input_file),
                        "error": _rec["error"]}), 500
    return jsonify({"ok": True, "file": os.path.basename(input_file),
                    "msg": "录制完成"})


@app.get("/api/rec/status")
def api_rec_status():
    proc = _rec["proc"]
    recording = _rec["active"] and proc is not None and proc.poll() is None
    return jsonify({
        "recording": recording,
        "active": _rec["active"],
        "error": _rec["error"] or ("录像进程提前退出，请停止录制以收尾" if _rec["active"] and not recording else ""),
        "file": os.path.basename(_rec["file"]) if _rec["file"] else "",
        "seconds": round(time.time() - _rec["started"]) if recording else 0,
        "transcode": dict(_transcode_job),
    })


@app.get("/api/rec/files")
def api_rec_files():
    items = []
    for f in sorted(_video_dir.glob("*.mp4"),
                    key=lambda p: p.stat().st_mtime, reverse=True):
        items.append({"name": f.name, "mb": round(f.stat().st_size / 1048576, 1)})
    return jsonify({"files": items})


def _video_file(name):
    """只接受 video/ 目录下的 mp4，挡住路径穿越。"""
    name = Path(str(name or "")).name
    if not name.endswith(".mp4") or name == ".mp4":
        return None
    path = _video_dir / name
    return path if path.is_file() else None


@app.post("/api/rec/rename")
def api_rec_rename():
    """命名或改名：统一成 时间戳_名称.mp4，已命名的换掉旧标签。"""
    payload = request.get_json(silent=True) or {}
    src = _video_file(payload.get("file"))
    if src is None:
        return jsonify({"ok": False, "error": "找不到这个视频"}), 400
    if _transcode_job["running"] and src.name in (
            _transcode_job["input"], _transcode_job["output"]):
        return jsonify({"ok": False, "error": "正在转码，不能改名"}), 409
    label = re.sub(r"[^\w-]+", "_", str(payload.get("name") or "")).strip("_")
    if not label:
        return jsonify({"ok": False, "error": "先填名称"}), 400
    # 已命名文件是 时间戳_标签.mp4，重命名时要换掉旧标签而不是往后追加。
    m = re.match(r"^(\d{8}_\d{6})", src.stem)
    base = m.group(1) if m else (src.stem[:-5] if src.stem.endswith("_h264") else src.stem)
    dst = _video_dir / f"{base}_{label}{src.suffix}"
    n = 2
    while dst.exists():
        dst = _video_dir / f"{base}_{label}_{n}{src.suffix}"
        n += 1
    try:
        src.rename(dst)
    except OSError as error:
        return jsonify({"ok": False, "error": f"改名失败: {error}"})
    if _rec["file"] == str(src):
        _rec["file"] = str(dst)
    for key in ("input", "output"):
        if _transcode_job[key] == src.name:
            _transcode_job[key] = dst.name
    return jsonify({"ok": True, "name": dst.name, "msg": f"已命名为 {dst.name}"})


@app.post("/api/rec/delete")
def api_rec_delete():
    """删除指定录像文件。"""
    payload = request.get_json(silent=True) or {}
    path = _video_file(payload.get("file"))
    if path is None:
        return jsonify({"ok": False, "error": "找不到这个视频"}), 400
    if _rec["active"] and str(path) == _rec["file"]:
        return jsonify({"ok": False, "error": "正在录制，不能删当前文件"}), 409
    if _transcode_job["running"] and path.name in (
            _transcode_job["input"], _transcode_job["output"]):
        return jsonify({"ok": False, "error": "正在转码，不能删这个文件"}), 409
    try:
        path.unlink()
    except OSError as error:
        return jsonify({"ok": False, "error": f"删除失败: {error}"})
    return jsonify({"ok": True, "msg": f"已删除 {path.name}"})


# ---------------- 曝光调试 ----------------
EXPOSURE_CTRLS = ("exposure_time_absolute", "gain")
_SAVED_CTRL_FILE = REPO_ROOT / "data" / "camera.json"


def _load_saved_controls():
    try:
        return json.loads(_SAVED_CTRL_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _pick_camera_or_error():
    device = _pick_device()
    if not device:
        return None, jsonify({"ok": False, "error": "没找到可用的摄像头"}), 400
    return device, None, None


@app.get("/api/camera/controls")
def api_camera_controls():
    device, err, code = _pick_camera_or_error()
    if err:
        return err, code
    ranges = ctrl_ranges(device)
    controls = []
    for name in EXPOSURE_CTRLS:
        lo, hi, step = ranges.get(name, (None, None, None))
        controls.append({"name": name, "value": read_ctrl(device, name),
                         "min": lo, "max": hi, "step": step or 1})
    return jsonify({"ok": True, "controls": controls,
                    "saved": _load_saved_controls(),
                    "device": device})


@app.post("/api/camera/controls")
def api_camera_set_controls():
    """停流、应用曝光参数，再恢复预览。"""
    payload = request.get_json(silent=True) or {}
    device, err, code = _pick_camera_or_error()
    if err:
        return err, code
    auto = bool(payload.get("auto"))
    values = payload.get("values") or {}
    requested = {}
    if not auto:
        try:
            ranges = ctrl_ranges(device)
            requested = {name: clamp_ctrl(int(values[name]), ranges.get(name))
                         for name in EXPOSURE_CTRLS if name in values}
        except (ValueError, TypeError):
            return jsonify({"ok": False, "error": "曝光或增益不是有效整数"}), 400
        if not requested:
            return jsonify({"ok": False, "error": "没有提供曝光或增益"}), 400
    with _cam_lock:
        if _rec["active"]:
            return jsonify({"ok": False, "error": "正在录制，请先停止录制再调曝光"}), 409
        was_running = _stream is not None
        close_stream()
        try:
            if was_running:
                open_stream(device, target_size=QUALITY_SIZES.get(_quality),
                            exposure_values=requested if not auto else None,
                            auto_exposure=auto)
            elif auto:
                if restore_auto_exposure(device) is None:
                    raise RuntimeError("无法切换自动曝光")
            else:
                run_v4l2(device, ["-c", "auto_exposure=1"])
                for name, value in requested.items():
                    run_v4l2(device, ["-c", f"{name}={value}"])
            mode = read_ctrl(device, "auto_exposure")
            current = {name: read_ctrl(device, name) for name in EXPOSURE_CTRLS}
        except (RuntimeError, subprocess.SubprocessError, OSError) as error:
            return jsonify({"ok": False, "error": f"曝光设置失败: {error}"}), 500
    if (not auto and (mode != 1 or any(current[name] != value
                 for name, value in requested.items()))) or (auto and mode not in (3, 0)):
        return jsonify({"ok": False, "error": "相机未保持设置，请检查曝光模式或其他占用相机的进程",
                        "mode": mode, "current": current}), 409
    return jsonify({"ok": True, "current": current,
                    "msg": "已恢复自动曝光" if auto else "已写入固定曝光"})


@app.post("/api/camera/controls/save")
def api_camera_save_controls():
    device, err, code = _pick_camera_or_error()
    if err:
        return err, code
    values = {name: read_ctrl(device, name) for name in EXPOSURE_CTRLS}
    if any(v is None for v in values.values()):
        return jsonify({"ok": False, "error": "读不到当前曝光值，先应用一次"}), 400
    _SAVED_CTRL_FILE.parent.mkdir(parents=True, exist_ok=True)
    _SAVED_CTRL_FILE.write_text(
        json.dumps({"device": device, "controls": values,
                    "at": time.strftime("%Y-%m-%d %H:%M:%S")},
                    ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return jsonify({"ok": True, "saved": values,
                    "msg": f"已记住：{values}。产线默认请照此改 tools/camera.py 的 DEFAULT_CONTROLS"})


HOSTNAME = ""
PORT = 8088


def main():
    global HOSTNAME, PORT, IFACE
    parser = argparse.ArgumentParser(description="现场部署向导（自检→装镜头）")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8088)))
    parser.add_argument("--hostname", default=os.environ.get("PORTAL_HOSTNAME", ""),
                        help="固定主机名访问地址，如 huanhong.local（需 avahi）")
    parser.add_argument("--iface", default=os.environ.get("WIFI_IFACE", IFACE_DEFAULT))
    args = parser.parse_args()

    HOSTNAME, PORT, IFACE = args.hostname, args.port, args.iface

    log.info("部署向导启动 %s:%s", args.host, args.port)
    log.info("进度文件: %s", PROGRESS_FILE)
    addrs = []
    try:
        r = subprocess.run(["ip", "-4", "-o", "addr", "show"],
                           capture_output=True, text=True, timeout=3)
        for line in r.stdout.splitlines():
            m = re.match(r"\d+:\s+(\S+)\s+inet\s+(\d+\.\d+\.\d+\.\d+)/", line)
            if m and not m.group(2).startswith("127."):
                addrs.append((m.group(1), m.group(2)))
    except (subprocess.SubprocessError, OSError):
        pass
    for ifname, ip in addrs:
        log.info("打开: http://%s:%s  (%s)", ip, args.port, ifname)
    if HOSTNAME:
        log.info("固定地址: http://%s:%s", HOSTNAME, args.port)
    try:
        app.run(host=args.host, port=args.port, threaded=True)
    finally:
        with _cam_lock:
            close_stream()


if __name__ == "__main__":
    main()
