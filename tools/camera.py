"""V4L2 参数、档位与 MJPG 帧流。"""

import logging
import re
import subprocess
import threading
import time
from collections import deque

LOG = logging.getLogger("camera")

JPEG_START = b"\xff\xd8"
JPEG_END = b"\xff\xd9"
READ_CHUNK = 64 * 1024
BUFFER_COUNT = 4

CONTROL_RE = re.compile(
    r"^\s*(?P<name>[a-zA-Z0-9_]+)\s+0x[0-9a-fA-F]+\s+\((?P<type>[^)]+)\)\s+:\s*(?P<body>.*)$"
)
FIELD_RE = re.compile(r"(\w+)=(-?\d+)")


# ---------------- 命令封装 ----------------
def v4l2_text(device, *args, timeout=8):
    """读取 v4l2-ctl 输出，失败返回空串。"""
    try:
        r = subprocess.run(
            ["v4l2-ctl", "-d", device, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return (r.stdout or "") + (r.stderr or "")
    except (subprocess.SubprocessError, OSError):
        return ""


def run_v4l2(device, args, check=True, timeout=8):
    """跑一条 v4l2-ctl。check=False 时把失败当"读不到"处理，不抛。"""
    result = subprocess.run(
        ["v4l2-ctl", "-d", device, *args],
        text=True,
        capture_output=True,
        timeout=timeout,
    )
    if check and result.returncode:
        raise RuntimeError(
            (result.stderr or result.stdout or "v4l2-ctl failed").strip()
        )
    return result.stdout


# ---------------- 控制项（曝光、增益、白平衡……） ----------------
def read_ctrl(device, name):
    """读单个控制项的当前值，读不到返回 None。"""
    m = re.search(rf"{name}:\s*(-?\d+)", v4l2_text(device, "-C", name))
    return int(m.group(1)) if m else None


def set_ctrl(device, name, value):
    v4l2_text(device, "-c", f"{name}={value}")


def ctrl_ranges(device):
    """解析控制项量程，返回 {名称: (min, max, step)}。"""
    out = {}
    for line in v4l2_text(device, "--list-ctrls").splitlines():
        m = re.match(r"\s*(\w+)\s+0x[0-9a-fA-F]+\s+\(\w+\)\s*:\s*(.*)$", line)
        if not m:
            continue
        name, tail = m.group(1), m.group(2)

        def num(key):
            mm = re.search(rf"{key}=(-?\d+)", tail)
            return int(mm.group(1)) if mm else None

        out[name] = (num("min"), num("max"), num("step"))
    return out


def clamp_ctrl(value, rng):
    """把值夹进相机量程，并按 step 对齐。量程读不到就原样返回。"""
    if not rng:
        return value
    lo, hi, step = rng
    if lo is None or hi is None:
        return value
    v = max(lo, min(hi, value))
    if step and step > 1:
        v = lo + ((v - lo) // step) * step
    return int(v)


# ---------------- 固定参数 ----------------
DEFAULT_CONTROLS = {
    "auto_exposure": 1,
    "exposure_time_absolute": 20,  # 100µs/单位
    "gain": 100,
    "brightness": 0,
    "contrast": 2,
    "saturation": 43,
    "hue": 0,
    "gamma": 108,
    "sharpness": 5,
    "white_balance_automatic": 0,
    "white_balance_temperature": 4600,
    "power_line_frequency": 1,
    "backlight_compensation": 0,
}

# 关自动白平衡后写固定色温；曝光模式→曝光→增益顺序不变。
CONTROL_ORDER = ("auto_exposure", "white_balance_automatic",
                 "white_balance_temperature", "exposure_time_absolute", "gain")

PREFER_SIZE = (1920, 1080)
FPS_CEIL = 30.0
FALLBACK_MODE = {"width": 1920, "height": 1080, "fps": 25}


def apply_controls_subset(device, names):
    """按 DEFAULT_CONTROLS 里的值写指定控制项（遵循 CONTROL_ORDER）。"""
    ranges = ctrl_ranges(device)
    order = [n for n in CONTROL_ORDER if n in names]
    order += [n for n in names if n not in order]
    for name in order:
        if name not in DEFAULT_CONTROLS:
            continue
        set_ctrl(device, name,
                 clamp_ctrl(DEFAULT_CONTROLS[name], ranges.get(name)))


def apply_controls(device):
    """写入固定控制项，返回 (已确认值, 问题列表)。"""
    ranges = ctrl_ranges(device)
    written, issues = {}, []
    order = [n for n in CONTROL_ORDER if n in DEFAULT_CONTROLS]
    order += [n for n in DEFAULT_CONTROLS if n not in order]
    for name in order:
        want = DEFAULT_CONTROLS[name]
        value = clamp_ctrl(want, ranges.get(name))
        set_ctrl(device, name, value)
        got = read_ctrl(device, name)
        if value != want:
            issues.append(f"{name}(想 {want}，超量程按 {value} 写)")
        elif got is None:
            issues.append(f"{name}(写入后读不回，未确认)")
        elif got != value:
            issues.append(f"{name}(想 {value}，实际 {got})")
        else:
            written[name] = value
    return written, issues


class V4L2Controls:
    """读写 V4L2 控制项（曝光、增益、白平衡……），供调试页调参用。"""

    def __init__(self, device):
        self.device = device

    def list_controls(self):
        output = run_v4l2(self.device, ["--list-ctrls-menus"], check=False)
        controls, current = [], None
        for line in output.splitlines():
            match = CONTROL_RE.match(line)
            if match:
                body = match.group("body")
                fields = {k: int(v) for k, v in FIELD_RE.findall(body)}
                value_match = re.search(r"value=(-?\d+)(?:\s+\((.*?)\))?", body)
                flags_match = re.search(r"flags=([a-zA-Z0-9_,]+)", body)
                current = {
                    "name": match.group("name"),
                    "type": match.group("type"),
                    "min": fields.get("min"),
                    "max": fields.get("max"),
                    "step": fields.get("step", 1),
                    "default": fields.get("default"),
                    "value": int(value_match.group(1)) if value_match else None,
                    "value_label": value_match.group(2)
                    if value_match and value_match.group(2)
                    else None,
                    "flags": flags_match.group(1).split(",") if flags_match else [],
                    "menu": [],
                }
                controls.append(current)
                continue
            menu = re.match(r"^\s+(-?\d+):\s*(.+)$", line)
            if current and menu:
                current["menu"].append(
                    {"value": int(menu.group(1)), "label": menu.group(2).strip()}
                )
        return controls

    def set_control(self, name, value):
        return self.set_controls({name: value})

    def set_controls(self, values):
        pairs = []
        for name, value in values.items():
            # 直接拼进命令行，名字只允许字母数字下划线
            if not re.match(r"^[a-zA-Z0-9_]+$", name):
                raise ValueError("invalid control name")
            pairs.append(f"{name}={int(value)}")
        if not pairs:
            raise ValueError("no controls supplied")
        run_v4l2(self.device, ["-c", ",".join(pairs)])
        return self.list_controls()


# ---------------- 档位与格式 ----------------
def read_actual_mode(device, fallback=(None, None, None)):
    """读取实际档位，失败返回 fallback。"""
    try:
        output = run_v4l2(device, ["--get-fmt-video", "--get-parm"], False)
    except (subprocess.SubprocessError, OSError):
        return fallback
    width, height, fps = fallback
    size_match = re.search(r"Width/Height\s*:\s*(\d+)\s*/\s*(\d+)", output)
    fps_match = re.search(r"Frames per second\s*:\s*([0-9.]+)", output)
    if size_match:
        width, height = int(size_match.group(1)), int(size_match.group(2))
    if fps_match:
        fps = round(float(fps_match.group(1)))
    return width, height, fps


def set_format(device, width, height, fps):
    """设置 MJPG 档位并读取实际生效值。"""
    width, height, fps = int(width), int(height), int(fps)
    run_v4l2(
        device,
        [
            "--set-fmt-video",
            f"width={width},height={height},pixelformat=MJPG",
            "--set-parm",
            str(fps),
        ],
    )
    return read_actual_mode(device, (width, height, fps))


def parse_formats(text):
    """解析 --list-formats-ext 输出，返回 {fmt: {size: [fps, ...]}}。"""
    out, fmt, size = {}, None, None
    for raw in text.splitlines():
        s = raw.strip()
        m = re.match(r"\[\d+\]:\s*'(\w+)'", s)
        if m:
            fmt, size = m.group(1), None
            out.setdefault(fmt, {})
            continue
        m = re.match(r"Size: Discrete (\d+x\d+)", s)
        if m and fmt:
            size = m.group(1)
            out[fmt].setdefault(size, [])
            continue
        m = re.search(r"\(([\d.]+) fps\)", s)
        if m and fmt and size:
            out[fmt][size].append(float(m.group(1)))
    return out


def mjpg_modes(device):
    """读取 MJPG 档位，按分辨率和帧率降序返回。"""
    try:
        text = run_v4l2(device, ["--list-formats-ext"], check=False)
    except (subprocess.SubprocessError, OSError):
        return []

    modes = []
    for size_text, fps_list in parse_formats(text).get("MJPG", {}).items():
        width, height = (int(v) for v in size_text.split("x"))
        for fps in fps_list:
            mode = {"width": width, "height": height, "fps": int(round(fps))}
            if mode not in modes:
                modes.append(mode)

    modes.sort(key=lambda m: (-m["width"] * m["height"], -m["fps"]))
    return modes


def pick_mode(device, target_size=None):
    """选目标分辨率下不超过帧率上限的最高帧率档位；未指定则沿用默认策略。"""
    modes = mjpg_modes(device)
    if not modes:
        return dict(FALLBACK_MODE)

    if target_size is None:
        fitting = [m for m in modes if m["width"] <= PREFER_SIZE[0]] or modes
        largest = max(m["width"] * m["height"] for m in fitting)
        same_size = [m for m in fitting if m["width"] * m["height"] == largest]
    else:
        same_size = [m for m in modes
                     if m["width"] == target_size[0] and m["height"] == target_size[1]]
        if not same_size:
            return dict(FALLBACK_MODE)
    usable = [m for m in same_size if m["fps"] <= FPS_CEIL] or same_size
    return max(usable, key=lambda m: m["fps"])


# ---------------- 原始 MJPG 流 ----------------
def iter_mjpeg_frames(process):
    """按 JPEG 起止标记从原始流中取帧。"""
    buffer = bytearray()
    while True:
        chunk = process.stdout.read(READ_CHUNK)
        if not chunk:
            break
        buffer.extend(chunk)
        while True:
            start = buffer.find(JPEG_START)
            if start < 0:
                buffer.clear()
                break
            end = buffer.find(JPEG_END, start + 2)
            if end < 0:
                if start:
                    del buffer[:start]
                break
            frame = bytes(buffer[start : end + 2])
            del buffer[: end + 2]
            yield frame


class RawMjpegStream:
    """持续读取 MJPG 帧，缓存最新一帧供多个消费端使用。"""

    def __init__(self, device, width=1920, height=1080, fps=30):
        self.device = device
        self.width, self.height, self.fps = int(width), int(height), int(fps)
        self.process = None
        self.thread = None
        self.running = False
        self.error = None
        self.latest = None
        self.sequence = 0
        self.received = 0
        self.frame_times = deque(maxlen=180)
        self.condition = threading.Condition()

    # --- 生命周期 ---
    def configure(self, width, height, fps, prepare=None):
        """停流、设档、执行 prepare，再启动流。"""
        width, height, fps = int(width), int(height), int(fps)
        if width < 1 or height < 1 or fps < 1 or fps > 120:
            raise ValueError("invalid video mode")

        self.stop()
        self.width, self.height, self.fps = set_format(self.device, width, height, fps)
        if prepare is not None:
            prepare()
        with self.condition:
            self.latest = None
            self.sequence = 0
            self.received = 0
            self.frame_times.clear()
            self.condition.notify_all()
        self.start()

    def start(self):
        if self.running:
            return
        self.process = subprocess.Popen(
            [
                "v4l2-ctl",
                "-d",
                self.device,
                f"--stream-mmap={BUFFER_COUNT}",
                "--stream-to=-",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        self.running = True
        self.error = None
        self.thread = threading.Thread(target=self._read_loop, daemon=True)
        self.thread.start()

    def stop(self):
        self.running = False
        if self.process is not None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
            self.process = None
        if self.thread is not None and self.thread is not threading.current_thread():
            self.thread.join(timeout=1)
            self.thread = None
        with self.condition:
            self.condition.notify_all()

    # --- 内部 ---
    def _read_loop(self):
        for frame in iter_mjpeg_frames(self.process):
            with self.condition:
                self.latest = frame
                self.sequence += 1
                self.received += 1
                self.frame_times.append(time.monotonic())
                self.condition.notify_all()
            if not self.running:
                break
        if self.running:
            self.error = "camera stream stopped"
        self.running = False
        with self.condition:
            self.condition.notify_all()

    # --- 消费 ---
    def next_frame(self, last_sequence=0, timeout=2):
        with self.condition:
            self.condition.wait_for(
                lambda: self.sequence > last_sequence or not self.running, timeout
            )
            return self.sequence, self.latest

    def snapshot(self):
        """最新一帧的 JPEG 字节，没出图时返回 None。"""
        with self.condition:
            return self.latest

    def status(self):
        now = time.monotonic()
        while self.frame_times and self.frame_times[0] < now - 3:
            self.frame_times.popleft()
        received_fps = 0.0
        if len(self.frame_times) > 1:
            received_fps = (len(self.frame_times) - 1) / (
                self.frame_times[-1] - self.frame_times[0]
            )
        return {
            "running": self.running,
            "device": self.device,
            "width": self.width,
            "height": self.height,
            "fps": self.fps,
            "received_fps": round(received_fps, 1),
            "frames": self.received,
            "error": self.error,
        }
