"""只保存相机设备偏好。"""
import json
from pathlib import Path

FILE = Path(__file__).resolve().parent.parent / 'data/portal/device.json'


def preferred_device():
    for path in (FILE, FILE.with_name('progress.json')):
        try:
            return json.loads(path.read_text())['camera_device']
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return ''


def remember_camera_device(device):
    FILE.parent.mkdir(parents=True, exist_ok=True)
    FILE.write_text(json.dumps({'camera_device': device}))
