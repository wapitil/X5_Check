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

# (id, 名称, 类型, 给人看的提示)
STEPS = [
    ("rgb", "三色灯", "out", "依次演示红、绿、蓝"),
    ("alarm", "报警器", "out", "输出一次报警信号"),
    ("start", "出发位光电", "in", "请遮挡出发位光电（或移开车）"),
    ("stop", "停车位光电", "in", "请遮挡停车位光电（或推车经过）"),
    ("switch", "学习开关", "in", "请拨动/按下学习开关"),
]
STEP_IDS = [s[0] for s in STEPS]
STEP_BY_ID = {s[0]: s for s in STEPS}

PENDING, ACTION, OUTPUT, WAITING, PASS, FAIL = (
    "pending", "action", "output", "waiting", "pass", "fail"
)
TERMINAL = (OUTPUT, PASS, FAIL)


class SelfCheck:
    """每次启动执行一轮，输出无回读，只统计实际收到的输入信号。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._running = False
        self._thread = None
        self._reset_states()

    def _reset_states(self):
        self._steps = {
            sid: {"status": PENDING, "detail": ""} for sid in STEP_IDS
        }
        self._stop.clear()
        self._error = ""

    def start(self):
        with self._lock:
            if self._running:
                return False, "自检正在进行"
            self._reset_states()
            self._running = True
            try:
                self._thread = threading.Thread(target=self._run, daemon=True)
                self._thread.start()
            except Exception:
                self._running = False
                self._error = "自检线程启动失败"
                log.exception(self._error)
                return False, self._error
        return True, "自检已开始"

    def stop(self):
        with self._lock:
            if not self._running:
                return False, "当前没有自检"
            self._stop.set()
        return True, "正在停止自检"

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
            stopped = self._stop.is_set()
            completed = sum(s["status"] in TERMINAL for s in steps)
            passed = sum(s["status"] == PASS for s in steps)
            inputs = sum(s["kind"] == "in" for s in steps)
            done = not (self._running or stopped or self._error) and completed == len(steps)
            return {
                "running": self._running,
                "stopping": self._running and stopped,
                "stopped": not self._running and stopped,
                "error": self._error,
                "steps": steps,
                "done": done,
                "completed": completed,
                "passed": passed,
                "inputs": inputs,
                "outputs": sum(s["status"] == OUTPUT for s in steps),
                "total": len(steps),
                "can_save": done and passed == inputs,
            }

    def _set(self, sid, status, detail=""):
        with self._lock:
            st = self._steps[sid]
            st["status"] = status
            st["detail"] = detail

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

    def _light(self, GPIO, pin, seconds):
        if self._stop.is_set():
            return
        try:
            self._set_color(GPIO, pin)
            self._stop.wait(seconds)
        finally:
            self._set_color(GPIO, None)

    def _drive(self, GPIO, sid):
        if sid == "alarm":
            try:
                GPIO.output(ALARM_PIN, GPIO.HIGH)
                self._stop.wait(ALARM_SECONDS)
            finally:
                GPIO.output(ALARM_PIN, GPIO.LOW)
        elif sid == "rgb":
            for pin in (RGB_RED_PIN, RGB_GREEN_PIN, RGB_BLUE_PIN):
                self._light(GPIO, pin, COLOR_SECONDS)
                if self._stop.wait(GAP_SECONDS):
                    return

    def _wait_signal(self, GPIO, sid):
        """轮询电平变化直到触发、停止或超时。"""
        pin, edge = {
            "start": (START_PIN, GPIO.BOTH),
            "stop": (STOP_PIN, GPIO.BOTH),
            "switch": (SWITCH_PIN, GPIO.FALLING),
        }[sid]
        deadline = time.monotonic() + WAIT_SECONDS
        last = GPIO.input(pin)
        while not self._stop.is_set():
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
            self._stop.wait(0.05)
        return False

    def _run(self):
        GPIO = None
        error = ""
        try:
            import Hobot.GPIO as GPIO
            if self._stop.is_set():
                return
            self._init_gpio(GPIO)
            for sid, name, kind, prompt in STEPS:
                if self._stop.is_set():
                    break
                if kind == "out":
                    self._set(sid, ACTION, prompt)
                    self._drive(GPIO, sid)
                    if self._stop.is_set():
                        break
                    detail = "已演示" if sid == "rgb" else "已输出"
                    self._set(sid, OUTPUT, detail + "（无回读）")
                else:
                    self._set(sid, WAITING, prompt)
                    ok = self._wait_signal(GPIO, sid)
                    if self._stop.is_set():
                        break
                    self._set(sid, PASS if ok else FAIL,
                              "信号已收到" if ok else f"{WAIT_SECONDS}秒内没等到触发")
                    if ok:
                        self._light(GPIO, RGB_GREEN_PIN, 2.0)
        except Exception as exc:
            error = f"自检异常：{exc}"
            log.exception("自检中途出错")
        finally:
            if GPIO is not None:
                try:
                    GPIO.cleanup()
                except Exception:
                    error += " GPIO 清理失败"
                    log.exception("GPIO 清理失败")
            with self._lock:
                self._error = error
                for st in self._steps.values():
                    if st["status"] not in TERMINAL:
                        st.update(status="skipped", detail="已中断" if st["status"] != PENDING else "未执行")
                self._running = False
