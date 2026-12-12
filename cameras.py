"""Preview the robot's three compressed camera topics without connecting the arms.

This process is separate from teleop and recording. Both can subscribe to the
same ROS image topics. Preview never calls the robot driver.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

NAMES = ("head", "left", "right")


def _complete_jpeg(data: bytes) -> bool:
    return len(data) >= 4 and data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9")


ARM_KEYS = ("leader_left", "leader_right", "robot_left", "robot_right")
_JOINT_TOPICS = {
    "leader_left": "/left/joint_states",
    "leader_right": "/right/joint_states",
    "robot_left": "/left_joint_states",
    "robot_right": "/right_joint_states",
}
_DEFAULT_TOPICS = {
    "head": "/head/camera/rgb",
    "left": "/left/camera/rgb",
    "right": "/right/camera/rgb",
}


def topic_map() -> dict[str, str]:
    raw = os.environ.get("XR_CAMERA_TOPICS", "").strip()
    if not raw:
        return dict(_DEFAULT_TOPICS)
    mapping = {}
    for part in raw.split(","):
        name, separator, topic = part.partition("=")
        if not separator or not name.strip() or not topic.strip():
            raise ValueError("XR_CAMERA_TOPICS 的格式是 head=/topic,left=/topic,right=/topic")
        mapping[name.strip()] = topic.strip()
    missing = [name for name in NAMES if name not in mapping]
    if missing:
        raise ValueError("XR_CAMERA_TOPICS 缺少 " + "、".join(missing))
    return {name: mapping[name] for name in NAMES}


class CameraHub:
    def __init__(self):
        self.directory: Path | None = None
        self.process: subprocess.Popen | None = None
        self.stderr_text = ""
        self._stderr_thread: threading.Thread | None = None

    def start(self) -> None:
        self.directory = Path(tempfile.mkdtemp(prefix="xr-onerobot-cameras-"))
        self.process = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--dir", str(self.directory)],
            stderr=subprocess.PIPE,
            text=True,
        )
        self._stderr_thread = threading.Thread(target=self._drain_stderr, name="xr-camera-log", daemon=True)
        self._stderr_thread.start()

    def latest_jpeg(self, name: str) -> tuple[int, bytes] | None:
        if name not in NAMES or self.directory is None:
            return None
        path = self.directory / f"{name}.jpg"
        try:
            stamp = path.stat().st_mtime_ns
            data = path.read_bytes()
        except OSError:
            return None
        if not _complete_jpeg(data):
            return None
        return stamp, data

    def status(self) -> dict:
        streams = {}
        for name in NAMES:
            age = None
            if self.directory is not None:
                path = self.directory / f"{name}.jpg"
                try:
                    age = round(max(0.0, time.time() - path.stat().st_mtime), 2)
                except OSError:
                    age = None
            streams[name] = {"ok": age is not None and age < 2, "age_s": age}
        running = self.process is not None and self.process.poll() is None
        error = ""
        if self.directory is not None:
            error_path = self.directory / "error.txt"
            try:
                lines = error_path.read_text(encoding="utf-8", errors="replace").strip().splitlines()
            except OSError:
                lines = []
            if lines:
                error = lines[-1]
        if not running and not error:
            error = (self.stderr_text or "相机进程已退出").strip().splitlines()[-1]
        return {"running": running, "error": error if not running or error else "", "streams": streams}

    def joints(self) -> dict:
        raw = {}
        if self.directory is not None:
            try:
                raw = json.loads((self.directory / "joints.json").read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                raw = {}
        now = time.time()
        arms = {}
        for key in ARM_KEYS:
            item = raw.get(key) if isinstance(raw, dict) else None
            stamp = item.get("t") if isinstance(item, dict) else None
            age = None if not isinstance(stamp, (int, float)) else round(max(0.0, now - stamp), 2)
            positions = item.get("positions") if isinstance(item, dict) else None
            arms[key] = {
                "ok": age is not None and age < 1.0 and isinstance(positions, list) and len(positions) > 0,
                "age_s": age,
                "positions": positions if isinstance(positions, list) else [],
            }
        return arms

    def close(self) -> None:
        process = self.process
        if process is None or process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()

    def _drain_stderr(self) -> None:
        if self.process is None or self.process.stderr is None:
            return
        chunks: list[str] = []
        for line in self.process.stderr:
            chunks.append(line)
            if sum(len(item) for item in chunks) > 4000:
                chunks = chunks[-20:]
            self.stderr_text = "".join(chunks)


def run(directory: Path) -> None:
    import rclpy
    from rclpy.node import Node
    from rclpy.qos import qos_profile_sensor_data
    from sensor_msgs.msg import CompressedImage, JointState

    topics = topic_map()
    rclpy.init()
    node = Node("xr_onerobot_camera_preview")
    joint_state: dict[str, dict] = {}
    last_dump = 0.0

    def publish_joints() -> None:
        temporary = directory / "joints.json.part"
        temporary.write_text(json.dumps(joint_state), encoding="utf-8")
        os.replace(temporary, directory / "joints.json")

    def on_joint(message, key: str) -> None:
        nonlocal last_dump
        names = list(message.name)
        positions = []
        for index, value in enumerate(message.position):
            label = names[index] if index < len(names) and names[index] else str(index + 1)
            positions.append({"name": str(label), "deg": round(math.degrees(float(value)), 1)})
        joint_state[key] = {"t": time.time(), "positions": positions[:12]}
        now = time.monotonic()
        if now - last_dump < 0.1:
            return
        last_dump = now
        publish_joints()

    def on_frame(message, name: str) -> None:
        data = bytes(message.data)
        if not _complete_jpeg(data):
            return
        target = directory / f"{name}.jpg"
        temporary = directory / f"{name}.jpg.part"
        temporary.write_bytes(data)
        os.replace(temporary, target)

    for name, topic in topics.items():
        node.create_subscription(
            CompressedImage,
            topic,
            lambda message, camera=name: on_frame(message, camera),
            qos_profile_sensor_data,
        )
    for key, topic in _JOINT_TOPICS.items():
        node.create_subscription(
            JointState,
            topic,
            lambda message, arm=key: on_joint(message, arm),
            qos_profile_sensor_data,
        )
    try:
        rclpy.spin(node)
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


def main() -> None:
    parser = argparse.ArgumentParser(description="订阅三路相机并写出最新 JPEG")
    parser.add_argument("--dir", required=True)
    args = parser.parse_args()
    directory = Path(args.dir)
    directory.mkdir(parents=True, exist_ok=True)
    try:
        run(directory)
    except ModuleNotFoundError as exc:
        if exc.name == "rclpy":
            message = "没有 ROS 环境。请先 source ~/h1_env.sh 再启动。\n"
        else:
            message = traceback.format_exc()
        (directory / "error.txt").write_text(message, encoding="utf-8")
        raise
    except Exception:
        (directory / "error.txt").write_text(traceback.format_exc(), encoding="utf-8")
        raise


if __name__ == "__main__":
    main()
