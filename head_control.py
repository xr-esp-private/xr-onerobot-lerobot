"""Standalone ROS 2 head pitch/yaw adjustment for the H1 teaching page.

Runs a separate ROS 2 worker subprocess so head controls work independently
from teleoperation and recording sessions, without importing rclpy in the
HTTP server or test process.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

DEFAULT_COMMAND_TOPIC = "/head/joint_states/update"
DEFAULT_STATE_TOPIC = "/head/joint_states"
PITCH_JOINT = "head_pitch_joint"
YAW_JOINT = "head_yaw_joint"
PITCH_LIMITS_DEG = (-28.0, 28.0)
YAW_LIMITS_DEG = (-90.0, 90.0)
MAX_STEP_DEG = 30.0
FEEDBACK_FRESH_S = 2.0
FEEDBACK_SYNC_AFTER_S = 2.5

_AXIS_SPECS = {
    "pitch": (PITCH_JOINT, PITCH_LIMITS_DEG),
    "yaw": (YAW_JOINT, YAW_LIMITS_DEG),
}


def command_topic() -> str:
    raw = os.environ.get("XR_HEAD_COMMAND_TOPIC", "").strip()
    return raw or DEFAULT_COMMAND_TOPIC


def state_topic() -> str:
    raw = os.environ.get("XR_HEAD_STATE_TOPIC", "").strip()
    return raw or DEFAULT_STATE_TOPIC


def default_head_status(topic: str | None = None) -> dict:
    return {
        "running": False,
        "error": "",
        "topic": topic or command_topic(),
        "pitch_deg": 0.0,
        "yaw_deg": 0.0,
        "target_pitch_deg": 0.0,
        "target_yaw_deg": 0.0,
        "feedback_ok": False,
        "pitch_limits": list(PITCH_LIMITS_DEG),
        "yaw_limits": list(YAW_LIMITS_DEG),
    }


def parse_head_step(data: dict) -> tuple[str, float]:
    if not isinstance(data, dict):
        raise ValueError("请求格式不正确。")
    axis = data.get("axis")
    if axis not in _AXIS_SPECS:
        raise ValueError("头部轴向仅支持 pitch 或 yaw。")
    raw_delta = data.get("delta_deg")
    if isinstance(raw_delta, bool) or (isinstance(raw_delta, str) and not raw_delta.strip()):
        raise ValueError("步进角度格式不正确。")
    try:
        delta = float(raw_delta)
    except (TypeError, ValueError):
        raise ValueError("步进角度格式不正确。") from None
    if not math.isfinite(delta) or delta == 0.0 or abs(delta) > MAX_STEP_DEG:
        raise ValueError(f"单步角度需在 ±{int(MAX_STEP_DEG)}° 以内且不能为 0。")
    return axis, delta


class HeadController:
    """Manage standalone head pitch/yaw stepping over a ROS 2 worker process."""

    def __init__(self, publisher=None, clock=time.monotonic):
        self._publisher = publisher
        self._clock = clock
        self._lock = threading.RLock()
        self._topic = command_topic()
        self._target_deg = {"pitch": 0.0, "yaw": 0.0}
        self._feedback_deg: dict[str, float | None] = {"pitch": None, "yaw": None}
        self._feedback_at: dict[str, float | None] = {"pitch": None, "yaw": None}
        self._last_command_at: dict[str, float | None] = {"pitch": None, "yaw": None}
        self.process: subprocess.Popen | None = None
        self.error = ""
        self.stderr_text = ""
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None

    def start(self) -> None:
        if self._publisher is not None:
            return
        with self._lock:
            if self.process is not None and self.process.poll() is None:
                return
            self.error = ""
            self.stderr_text = ""
            self.process = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), "--worker"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
            self._stdout_thread = threading.Thread(
                target=self._drain_stdout,
                name="xr-head-out",
                daemon=True,
            )
            self._stderr_thread = threading.Thread(
                target=self._drain_stderr,
                name="xr-head-err",
                daemon=True,
            )
            self._stdout_thread.start()
            self._stderr_thread.start()

    def update_feedback(
        self,
        pitch_deg: float | None = None,
        yaw_deg: float | None = None,
    ) -> None:
        now = self._clock()
        with self._lock:
            for axis, value in (("pitch", pitch_deg), ("yaw", yaw_deg)):
                if value is None:
                    continue
                numeric = float(value)
                if math.isfinite(numeric):
                    self._feedback_deg[axis] = round(numeric, 1)
                    self._feedback_at[axis] = now

    def status(self) -> dict:
        with self._lock:
            now = self._clock()
            running = (
                True
                if self._publisher is not None
                else (self.process is not None and self.process.poll() is None)
            )
            error = self.error
            if not running and not error and self.stderr_text:
                lines = self.stderr_text.strip().splitlines()
                if lines:
                    error = lines[-1]
            if not running and not error and self._publisher is None and self.process is not None:
                error = "头部控制进程已退出"

            pitch_fresh = self._is_feedback_fresh("pitch", now)
            yaw_fresh = self._is_feedback_fresh("yaw", now)
            return {
                "running": running,
                "error": error if not running or error else "",
                "topic": self._topic,
                "pitch_deg": self._display_angle("pitch", now),
                "yaw_deg": self._display_angle("yaw", now),
                "target_pitch_deg": round(self._target_deg["pitch"], 1),
                "target_yaw_deg": round(self._target_deg["yaw"], 1),
                "feedback_ok": pitch_fresh or yaw_fresh,
                "pitch_limits": list(PITCH_LIMITS_DEG),
                "yaw_limits": list(YAW_LIMITS_DEG),
            }

    def step(self, axis: str, delta_deg: float) -> dict:
        axis, delta = parse_head_step({"axis": axis, "delta_deg": delta_deg})
        joint_name, (low, high) = _AXIS_SPECS[axis]
        with self._lock:
            now = self._clock()
            base = self._base_angle(axis, now)
            target = round(min(high, max(low, base + delta)), 1)
            self._publish([joint_name], [math.radians(target)])
            self._target_deg[axis] = target
            self._last_command_at[axis] = now
            return self.status()

    def center(self) -> dict:
        with self._lock:
            now = self._clock()
            self._publish([PITCH_JOINT, YAW_JOINT], [0.0, 0.0])
            self._target_deg["pitch"] = 0.0
            self._target_deg["yaw"] = 0.0
            self._last_command_at["pitch"] = now
            self._last_command_at["yaw"] = now
            return self.status()

    def close(self) -> None:
        process = self.process
        if process is None:
            return
        if process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:
                pass
        if process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    def _is_feedback_fresh(self, axis: str, now: float) -> bool:
        stamp = self._feedback_at[axis]
        value = self._feedback_deg[axis]
        if stamp is None or value is None:
            return False
        age = now - stamp
        return 0.0 <= age < FEEDBACK_FRESH_S

    def _should_sync_from_feedback(self, axis: str, now: float) -> bool:
        if not self._is_feedback_fresh(axis, now):
            return False
        last_cmd = self._last_command_at[axis]
        return last_cmd is None or (now - last_cmd) >= FEEDBACK_SYNC_AFTER_S

    def _base_angle(self, axis: str, now: float) -> float:
        if self._should_sync_from_feedback(axis, now):
            feedback = self._feedback_deg[axis]
            if feedback is not None:
                return feedback
        return self._target_deg[axis]

    def _display_angle(self, axis: str, now: float) -> float:
        if self._should_sync_from_feedback(axis, now):
            feedback = self._feedback_deg[axis]
            if feedback is not None:
                return round(feedback, 1)
        return round(self._target_deg[axis], 1)

    def _publish(self, names: list[str], positions: list[float]) -> None:
        if self._publisher is not None:
            self._publisher(names, positions)
            return
        process = self.process
        if process is None or process.poll() is not None or process.stdin is None:
            detail = self.error or (self.stderr_text.strip().splitlines()[-1] if self.stderr_text.strip() else "")
            raise RuntimeError(detail or "头部控制进程未运行。")
        payload = json.dumps({"names": names, "positions": positions}, separators=(",", ":"))
        try:
            process.stdin.write(payload + "\n")
            process.stdin.flush()
        except OSError as exc:
            raise RuntimeError(f"发送头部指令失败：{exc}") from exc

    def _drain_stdout(self) -> None:
        process = self.process
        if process is None or process.stdout is None:
            return
        for line in process.stdout:
            text = line.strip()
            if not text:
                continue
            try:
                msg = json.loads(text)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue
            kind = msg.get("type")
            if kind == "feedback":
                self.update_feedback(
                    pitch_deg=msg.get("pitch_deg"),
                    yaw_deg=msg.get("yaw_deg"),
                )
            elif kind == "error":
                with self._lock:
                    self.error = str(msg.get("error", "")).strip()

    def _drain_stderr(self) -> None:
        process = self.process
        if process is None or process.stderr is None:
            return
        chunks: list[str] = []
        for line in process.stderr:
            chunks.append(line)
            if sum(len(item) for item in chunks) > 4000:
                chunks = chunks[-20:]
            with self._lock:
                self.stderr_text = "".join(chunks)


def _emit_worker(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def run_worker() -> None:
    try:
        import rclpy
        from rclpy.node import Node
        from rclpy.qos import qos_profile_sensor_data
        from sensor_msgs.msg import JointState
    except ModuleNotFoundError as exc:
        if exc.name == "rclpy":
            _emit_worker({"type": "error", "error": "没有 ROS 环境。请先 source ~/h1_env.sh 再启动。"})
        else:
            _emit_worker({"type": "error", "error": traceback.format_exc().strip().splitlines()[-1]})
        raise

    cmd_topic = command_topic()
    fb_topic = state_topic()
    rclpy.init()
    node = Node("xr_onerobot_head_control")
    publisher = node.create_publisher(JointState, cmd_topic, 10)

    state = {"pitch_deg": None, "yaw_deg": None}
    last_emit = 0.0
    emit_lock = threading.Lock()

    def on_joint_state(message) -> None:
        nonlocal last_emit
        names = list(message.name)
        positions = list(message.position)
        updated = False
        with emit_lock:
            for index, joint_name in enumerate(names):
                if index >= len(positions):
                    break
                if joint_name == PITCH_JOINT:
                    state["pitch_deg"] = round(math.degrees(float(positions[index])), 1)
                    updated = True
                elif joint_name == YAW_JOINT:
                    state["yaw_deg"] = round(math.degrees(float(positions[index])), 1)
                    updated = True
            if not updated:
                return
            now = time.monotonic()
            if now - last_emit < 0.1:
                return
            last_emit = now
            _emit_worker(
                {
                    "type": "feedback",
                    "pitch_deg": state["pitch_deg"],
                    "yaw_deg": state["yaw_deg"],
                }
            )

    topics = [fb_topic]
    if "/joint_states" not in topics:
        topics.append("/joint_states")
    for topic in topics:
        node.create_subscription(JointState, topic, on_joint_state, qos_profile_sensor_data)

    def command_loop() -> None:
        try:
            for line in sys.stdin:
                text = line.strip()
                if not text:
                    continue
                try:
                    data = json.loads(text)
                except json.JSONDecodeError:
                    continue
                names = data.get("names")
                positions = data.get("positions")
                if not isinstance(names, list) or not isinstance(positions, list) or len(names) != len(positions):
                    continue
                msg = JointState()
                msg.header.stamp = node.get_clock().now().to_msg()
                msg.name = [str(name) for name in names]
                msg.position = [float(value) for value in positions]
                publisher.publish(msg)
        finally:
            if rclpy.ok():
                rclpy.shutdown()

    reader = threading.Thread(target=command_loop, name="xr-head-cmd", daemon=True)
    reader.start()

    try:
        rclpy.spin(node)
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


def main() -> None:
    parser = argparse.ArgumentParser(description="H1 头部控制工作进程")
    parser.add_argument("--worker", action="store_true")
    args = parser.parse_args()
    if args.worker:
        try:
            run_worker()
        except ModuleNotFoundError:
            raise
        except Exception as exc:
            _emit_worker({"type": "error", "error": f"{type(exc).__name__}: {exc}"})
            raise


if __name__ == "__main__":
    main()
