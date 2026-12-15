"""GPIO 硬件自检状态机。"""

import logging
import threading
import time

log = logging.getLogger("selfcheck")

# BOARD 引脚编号
START_PIN, STOP_PIN, SWITCH_PIN = 3, 5, 7
RGB_RED_PIN, RGB_GREEN_PIN, RGB_BLUE_PIN = 11, 13, 19
ALARM_PIN = 15

COLOR_SECONDS = 3.0
GAP_SECONDS = 0.6
ALARM_SECONDS = 0.8
WAIT_SECONDS = 30
CONFIRM_TIMEOUT = 30

# (id, 名称, 类型, 给人看的提示)
STEPS = [
    ("rgb", "三色灯", "out", "三色灯应依次亮红、绿、蓝，请确认都看到了"),
    ("alarm", "报警器", "out", "报警器应响一声，请确认听到了"),
    ("start", "出发位光电", "in", "请遮挡出发位光电（或移开车）"),
    ("stop", "停车位光电", "in", "请遮挡停车位光电（或推车经过）"),
    ("switch", "学习开关", "in", "请拨动/按下学习开关"),
]
STEP_IDS = [s[0] for s in STEPS]
STEP_BY_ID = {s[0]: s for s in STEPS}

PENDING, ACTION, CONFIRM, WAITING, PASS, FAIL = (
    "pending", "action", "confirm", "waiting", "pass", "fail"
)
TERMINAL = (PASS, FAIL)


class SelfCheck:
    """一次自检。start 起后台线程，网页轮询 snapshot，confirm 人工确认输出项。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._steps = {}
        self._confirms = {}
        self._running = False
        self._thread = None
        self._gpio = None
        self._reset_states()

    # ---------- 对外 ----------
    def _reset_states(self):
        self._steps = {
            sid: {"status": PENDING, "detail": ""} for sid in STEP_IDS
        }
        self._confirms = {}

    def start(self):
        with self._lock:
            if self._running:
                return False, "自检正在进行"
            self._reset_states()
            self._running = True
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
        return True, "自检已开始"

    def confirm(self, step_id, ok):
        """人确认某个输出项正常/不正常。只有停在 confirm 的步骤收得进。"""
        with self._lock:
            if not self._running:
                return False, "当前没有自检"
            state = self._steps.get(step_id)
            if state is None or state["status"] != CONFIRM:
                return False, "这一步不在等待确认"
            self._confirms[step_id] = bool(ok)
        return True, "已记录"

    def snapshot(self):
        with self._lock:
            steps = []
            for sid, name, kind, prompt in STEPS:
                st = self._steps[sid]
                steps.append(
                    {
                        "id": sid,
                        "name": name,
                        "kind": kind,
                        "prompt": prompt,
                        "status": st["status"],
                        "detail": st["detail"],
                    }
                )
            done = all(s["status"] in TERMINAL for s in steps)
            passed = sum(1 for s in steps if s["status"] == PASS)
            return {
                "running": self._running,
                "steps": steps,
                "done": done,
                "passed": passed,
                "total": len(steps),
                "ok": done and passed == len(steps),
            }

    # ---------- 内部 ----------
    def _set(self, sid, status, detail=""):
        with self._lock:
            st = self._steps[sid]
            st["status"] = status
            st["detail"] = detail

    def _pause(self, seconds):
        """等待指定秒数。"""
        time.sleep(seconds)

    def _wait_confirm(self, sid):
        """等人点确认；返回 True/False，超时返回 False。"""
        deadline = time.monotonic() + CONFIRM_TIMEOUT
        while True:
            with self._lock:
                if sid in self._confirms:
                    return self._confirms[sid]
            if time.monotonic() >= deadline:
                self._set(sid, FAIL, "等待确认超时")
                return False
            time.sleep(0.1)

    def _init_gpio(self, GPIO):
        GPIO.setwarnings(False)
        GPIO.setmode(GPIO.BOARD)
        for pin in (START_PIN, STOP_PIN, SWITCH_PIN):
            GPIO.setup(pin, GPIO.IN)
        GPIO.setup(ALARM_PIN, GPIO.OUT, initial=GPIO.LOW)
        # 三色灯低电平点亮，先全灭
        for pin in (RGB_RED_PIN, RGB_GREEN_PIN, RGB_BLUE_PIN):
            GPIO.setup(pin, GPIO.OUT, initial=GPIO.HIGH)

    @staticmethod
    def _set_color(GPIO, pin):
        for p in (RGB_RED_PIN, RGB_GREEN_PIN, RGB_BLUE_PIN):
            GPIO.output(p, GPIO.LOW if p == pin else GPIO.HIGH)

    def _drive(self, GPIO, sid):
        """执行一个输出项的动作。"""
        if sid == "alarm":
            GPIO.output(ALARM_PIN, GPIO.HIGH)
            self._pause(ALARM_SECONDS)
            GPIO.output(ALARM_PIN, GPIO.LOW)
        elif sid == "rgb":
            for pin in (RGB_RED_PIN, RGB_GREEN_PIN, RGB_BLUE_PIN):
                self._set_color(GPIO, pin)
                self._pause(COLOR_SECONDS)
                self._set_color(GPIO, None)
                self._pause(GAP_SECONDS)

    def _wait_signal(self, GPIO, sid):
        """轮询电平变化直到触发或超时。"""
        pin, edge = {
            "start": (START_PIN, GPIO.BOTH),
            "stop": (STOP_PIN, GPIO.BOTH),
            "switch": (SWITCH_PIN, GPIO.FALLING),
        }[sid]
        deadline = time.monotonic() + WAIT_SECONDS
        last = GPIO.input(pin)
        while True:
            now = GPIO.input(pin)
            if edge == GPIO.BOTH:
                hit = now != last          # 任一变化（遮挡或离开都算）
            else:                          # FALLING：高→低
                hit = last and not now
            last = now
            if hit:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    def _run(self):
        try:
            import Hobot.GPIO as GPIO
        except Exception as error:  # 本机/非板子环境
            log.exception("Hobot.GPIO 不可用，自检无法进行")
            self._set(STEP_IDS[0], FAIL, f"无法加载 GPIO: {error}")
            with self._lock:
                self._running = False
            return

        try:
            self._init_gpio(GPIO)
            for sid, name, kind, prompt in STEPS:
                if kind == "out":
                    self._set(sid, ACTION, "正在驱动输出…")
                    self._drive(GPIO, sid)
                    self._set(sid, CONFIRM, prompt)
                    ok = self._wait_confirm(sid)
                    if self._steps[sid]["status"] != FAIL:  # 超时里已置 fail
                        self._set(sid, PASS if ok else FAIL,
                                  "人工确认正常" if ok else "人工确认异常")
                else:
                    self._set(sid, WAITING, prompt)
                    ok = self._wait_signal(GPIO, sid)
                    self._set(sid, PASS if ok else FAIL,
                              "信号已收到" if ok else f"{WAIT_SECONDS}秒内没等到触发")
                if sid != "rgb" and ok and self._steps["rgb"]["status"] == PASS:
                    try:
                        self._set_color(GPIO, RGB_GREEN_PIN)
                        self._pause(2.0)
                    finally:
                        self._set_color(GPIO, None)
            log.info("自检结束: %s", self.snapshot()["passed"] )  # 占位，详情看 snapshot
        except Exception:
            log.exception("自检中途出错")
        finally:
            try:
                GPIO.cleanup()
            except Exception:
                pass
            with self._lock:
                self._running = False
