"""持久化现场配置进度。"""

import json
import threading
import time
from pathlib import Path

STEPS = ("selfcheck", "camera")
PROGRESS_FILE = (
    Path(__file__).resolve().parent.parent / "data" / "portal" / "progress.json"
)
PROGRESS_FILE.parent.mkdir(parents=True, exist_ok=True)
_progress_lock = threading.Lock()


def _blank_progress():
    return {
        "steps": {s: {"done": False, "detail": "", "at": None} for s in STEPS},
        "current": 0,
        "configured": False,
        "camera_device": "",
    }


def load_progress():
    try:
        data = json.loads(PROGRESS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _blank_progress()
    base = _blank_progress()
    for step in STEPS:
        base["steps"][step].update((data.get("steps") or {}).get(step) or {})
    base["current"] = int(data.get("current", 0))
    base["camera_device"] = str(data.get("camera_device") or "")
    if "configured" in data:
        base["configured"] = bool(data["configured"])
    else:
        base["configured"] = all(base["steps"][s]["done"] for s in STEPS)
    return base


def save_progress(data):
    PROGRESS_FILE.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def mark_done(step, detail=""):
    with _progress_lock:
        p = load_progress()
        p["steps"][step] = {
            "done": True,
            "detail": detail,
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        if step in STEPS:
            idx = STEPS.index(step)
            p["current"] = max(p["current"], min(idx + 1, len(STEPS)))
        p["configured"] = all(p["steps"][s]["done"] for s in STEPS)
        save_progress(p)
    return p


def reset_progress():
    with _progress_lock:
        p = _blank_progress()
        save_progress(p)
    return p


def remember_camera_device(device):
    with _progress_lock:
        p = load_progress()
        if p["camera_device"] != device:
            p["camera_device"] = device
            save_progress(p)


def step_name(step):
    return {"selfcheck": "硬件自检", "camera": "装镜头看画面"}.get(step, step)
