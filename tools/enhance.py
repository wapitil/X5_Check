"""共享 JPEG 编码和网面取景范围。"""
import cv2

PREVIEW_ROI = {'top': 0.12, 'bottom': 0.86, 'left': 0.0, 'right': 1.0}


def encode_jpeg(img, quality=92):
    ok, out = cv2.imencode('.jpg', img, [cv2.IMWRITE_JPEG_QUALITY, quality])
    return out.tobytes() if ok else None
