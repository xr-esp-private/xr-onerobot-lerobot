"""Teleop and one-episode recording for the official H1 LeRobot stack.

The web server calls this module. Stopping sets an in-memory flag that the
record loop already understands; the episode is saved with save_episode()
and finalized before the robot is disconnected. A keyboard hook is not used,
because lerobot-record listens to the machine keyboard rather than stdin.
"""

from __future__ import annotations

import logging
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger("xr-onerobot")

PHASES = ("idle", "connecting", "teleop", "recording", "saving")
_PHASE_TEXT = {
    "connecting": "连接",
    "teleop": "遥操",
    "recording": "录制",
    "saving": "保存",
}
_PLUGINS = False
_ROBOT_ARGS = [
    "--robot.type=onero_h1",
    "--robot.id=h1",
    "--robot.use_cameras=true",
    '--robot.camera_names=["head","left","right"]',
    "--robot.auto_start_arm_node=false",
    "--teleop.type=onero_h1_ros_joint",
    "--teleop.id=exo",
    "--teleop.left_arm_topic=/left/joint_states",
    "--teleop.right_arm_topic=/right/joint_states",
    "--display_data=false",
]


class SessionBusy(Exception):
    def __init__(self, phase: str):
        label = _PHASE_TEXT.get(phase, phase)
        super().__init__(f"当前正在{label}，请先结束。")
        self.phase = phase


class SessionIdle(Exception):
    pass


@dataclass(frozen=True)
class RecordForm:
    duration_s: float
    task: str
    repo_id: str
    fps: int


def parse_record_form(data: dict) -> RecordForm:
    if not isinstance(data, dict):
        raise ValueError("请求格式不正确。")
    duration = _number(data.get("duration_s"), "录制时长请填 1 到 3600 秒。")
    if duration < 1 or duration > 3600:
        raise ValueError("录制时长请填 1 到 3600 秒。")
    task = str(data.get("task", "")).strip()
    if not task:
        raise ValueError("请填写任务描述。")
    if len(task) > 300:
        raise ValueError("任务描述请控制在 300 字以内。")
    repo_id = str(data.get("repo_id") or "xrrobot/fold").strip()
    if repo_id.count("/") != 1 or ".." in repo_id:
        raise ValueError("数据集 ID 需要形如 my/test，中间一个斜杠。")
    user, name = repo_id.split("/", 1)
    if not _id_piece(user) or not _id_piece(name):
        raise ValueError("数据集 ID 只使用字母、数字、点、下划线和短横线。")
    fps_value = data.get("fps", 30)
    fps_number = _number(fps_value, "帧率请填 1 到 60 的整数。")
    if fps_number != int(fps_number) or not 1 <= int(fps_number) <= 60:
        raise ValueError("帧率请填 1 到 60 的整数。")
    return RecordForm(duration_s=duration, task=task, repo_id=repo_id, fps=int(fps_number))


def discard_unsaved(root: Path, repo_id: str) -> None:
    """Remove a dataset directory created for a session that did not save."""
    if repo_id.count("/") != 1 or ".." in repo_id:
        return
    user, name = repo_id.split("/", 1)
    resolved = root.resolve()
    if resolved.name != name or resolved.parent.name != user or not resolved.is_dir():
        return
    shutil.rmtree(resolved)


def _default_arm_launcher(executable: str, mode: str):
    from onero_h1_lerobot.arm_node import ArmNodeLauncher, resolve_remaps

    return ArmNodeLauncher(executable=executable, remaps=resolve_remaps(mode))


class LeaderArmKeeper:
    """Keep official ``arm_record_node`` alive across episodes so the leader arm
    stays in gravity compensation instead of dropping on every disconnect/restart.
    """

    def __init__(
        self,
        launcher_factory=None,
        ready_timeout_s: float = 5.0,
        settle_after_ready_s: float = 0.4,
        health_check=None,
    ):
        self._lock = threading.RLock()
        self._launcher_factory = launcher_factory or _default_arm_launcher
        self._ready_timeout_s = ready_timeout_s
        self._settle_after_ready_s = settle_after_ready_s
        self._health_check = health_check
        self._launcher = None
        self._handshake_ok = False
        self._last_handshake_offset = 0

    def is_alive(self) -> bool:
        with self._lock:
            if self._launcher is None:
                return False
            proc = getattr(self._launcher, "_process", None)
            if proc is not None:
                return proc.poll() is None
            started = bool(getattr(self._launcher, "started", False))
            if not started:
                return False
            if hasattr(self._launcher, "is_running"):
                return bool(self._launcher.is_running())
            return True

    def mark_handshake_ok(self) -> None:
        with self._lock:
            self._handshake_ok = True
            self._last_handshake_offset = self.log_offset() or 0

    def _log_has_fault_since(self, offset: int) -> bool:
        log_path = getattr(self._launcher, "_log_path", None)
        if not log_path:
            return False
        path = log_path if isinstance(log_path, Path) else Path(str(log_path))
        if not path.is_file():
            return False
        try:
            with path.open("rb") as handle:
                handle.seek(max(0, int(offset)))
                tail = handle.read().decode("utf-8", "ignore")
        except OSError:
            return False
        return any(marker in tail for marker in ("all motors disabled", "Motor ID ", "signal_handler("))

    def _needs_restart(self) -> str | None:
        with self._lock:
            if not self.is_alive():
                return "not running"
            if not self._handshake_ok:
                return "未完成上次遥操握手"
            if self._health_check is not None:
                try:
                    healthy = bool(self._health_check())
                except Exception:
                    healthy = False
                if not healthy:
                    return "示教臂关节反馈中断"
            if self._log_has_fault_since(self._last_handshake_offset):
                return "日志检测到主臂电机失能或报错"
            return None

    def ensure_running(self, executable: str = "arm_record_node", mode: str = "teleop") -> bool:
        with self._lock:
            if self._launcher is not None:
                reason = self._needs_restart()
                if reason is None:
                    logger.info("复用常驻主臂程序，保持重力补偿不重启")
                    return True
                logger.warning("常驻主臂需要重启（%s），重新启动主臂程序", reason)
                self.release()
            self._launcher = None
            self._handshake_ok = False
            self._last_handshake_offset = 0
            launcher = self._launcher_factory(executable, mode)
            if not launcher.start():
                return False
            if getattr(launcher, "log_available", False) and hasattr(launcher, "wait_for_log_markers"):
                launcher.wait_for_log_markers(("Ready to Run...",), 0, self._ready_timeout_s)
            if self._settle_after_ready_s > 0:
                time.sleep(self._settle_after_ready_s)
            self._launcher = launcher
            return True

    def log_offset(self) -> int | None:
        with self._lock:
            if not self.is_alive():
                return None
            if not getattr(self._launcher, "log_available", False) or not hasattr(self._launcher, "log_offset"):
                return None
            return int(self._launcher.log_offset())

    def wait_for_handshake(self, start_offset: int | None, timeout_s: float = 2.0) -> bool | None:
        with self._lock:
            if start_offset is None or not self.is_alive():
                return None
            if not getattr(self._launcher, "log_available", False) or not hasattr(
                self._launcher, "wait_for_log_markers"
            ):
                return None
            return bool(self._launcher.wait_for_log_markers(("joystick_info:20 ",), start_offset, timeout_s))

    def release(self) -> bool:
        with self._lock:
            self._handshake_ok = False
            self._last_handshake_offset = 0
            if self._launcher is None:
                return False
            launcher = self._launcher
            self._launcher = None
            launcher.stop()
            return True


class Session:
    def __init__(self, teleop_runner=None, record_runner=None, leader_keeper: LeaderArmKeeper | None = None):
        self._leader_keeper = leader_keeper or LeaderArmKeeper()
        if teleop_runner is None:
            self._teleop_runner = lambda events, report: run_teleop(
                events, report, leader_keeper=self._leader_keeper
            )
        else:
            self._teleop_runner = teleop_runner
        if record_runner is None:
            self._record_runner = lambda form, events, report: run_record(
                form, events, report, leader_keeper=self._leader_keeper
            )
        else:
            self._record_runner = record_runner
        self._lock = threading.RLock()
        self._events = {"exit_early": False, "rerecord_episode": False, "stop_recording": False}
        self._done = threading.Event()
        self._done.set()
        self._thread: threading.Thread | None = None
        self._loop_started: float | None = None
        self.phase = "idle"
        self.mode = "idle"
        self.error = ""
        self.notice = ""
        self.dataset_id = ""
        self.dataset_root = ""
        self.saved = False
        self.announce = ""
        self.elapsed_s = 0.0
        self.duration_s = 0.0
        self.task = ""
        self.repo_id = ""
        self.fps = 30

    def status(self) -> dict:
        with self._lock:
            elapsed = self.elapsed_s
            if self.phase == "recording" and self._loop_started is not None:
                elapsed = time.monotonic() - self._loop_started
            return {
                "phase": self.phase,
                "mode": self.mode,
                "error": self.error,
                "notice": self.notice,
                "dataset_id": self.dataset_id,
                "dataset_root": self.dataset_root,
                "saved": self.saved,
                "announce": self.announce,
                "elapsed_s": round(elapsed, 1),
                "duration_s": self.duration_s,
                "task": self.task,
                "repo_id": self.repo_id,
                "fps": self.fps,
                "leader_hold": self._leader_keeper.is_alive(),
            }

    def report(self, **fields) -> None:
        with self._lock:
            phase = fields.get("phase")
            if phase == "recording" and self._loop_started is None:
                self._loop_started = time.monotonic()
            if phase == "saving" and self._loop_started is not None:
                self.elapsed_s = time.monotonic() - self._loop_started
            for key in ("phase", "error", "notice", "dataset_id", "dataset_root", "saved", "announce"):
                if key in fields:
                    setattr(self, key, fields[key])

    def start_teleop(self) -> dict:
        self._start("teleop", self._run_teleop, ())
        return self.status()

    def start_record(self, form: RecordForm) -> dict:
        with self._lock:
            self._ensure_idle()
            self.duration_s = form.duration_s
            self.task = form.task
            self.repo_id = form.repo_id
            self.fps = form.fps
            self._start("record", self._run_record, (form,))
        return self.status()

    def stop_teleop(self, timeout: float = 180) -> dict:
        return self._stop("teleop", timeout)

    def stop_record(self, timeout: float = 180) -> dict:
        return self._stop("record", timeout)

    def request_stop(self) -> None:
        with self._lock:
            self._events["exit_early"] = True
            self._events["stop_recording"] = True

    def release_leader(self) -> dict:
        with self._lock:
            self._ensure_idle()
            released = self._leader_keeper.release()
            self.error = ""
            self.notice = "已释放示教臂" if released else "示教臂当前未运行"
            return self.status()

    def close(self) -> None:
        try:
            self._leader_keeper.release()
        except Exception:
            logger.exception("释放常驻主臂程序失败")

    def wait(self) -> None:
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join()

    def _start(self, mode: str, target, args: tuple) -> None:
        with self._lock:
            self._ensure_idle()
            self.phase = "connecting"
            self.mode = mode
            self.error = ""
            self.notice = ""
            self.dataset_id = ""
            self.dataset_root = ""
            self.saved = False
            self.announce = ""
            self.elapsed_s = 0.0
            self._loop_started = None
            self._events = {"exit_early": False, "rerecord_episode": False, "stop_recording": False}
            done = threading.Event()
            self._done = done
            # 非守护线程：服务进程收到中断时也要等 save_episode 写完。
            thread = threading.Thread(target=target, args=(*args, done), name=f"xr-{mode}")
            thread.daemon = False
            self._thread = thread
            thread.start()

    def _stop(self, mode: str, timeout: float) -> dict:
        with self._lock:
            if self.mode != mode or self.phase == "idle":
                if self.phase == "idle":
                    raise SessionIdle("当前没有在进行的操作。")
                raise SessionBusy(self.phase)
            self._events["exit_early"] = True
            self._events["stop_recording"] = True
            done = self._done
        if not done.wait(timeout):
            raise TimeoutError("保存仍在进行，请不要关闭页面。")
        return self.status()

    def _ensure_idle(self) -> None:
        if self.phase != "idle":
            raise SessionBusy(self.phase)

    def _run_teleop(self, done: threading.Event) -> None:
        self._guard(done, lambda: self._teleop_runner(self._events, self.report))

    def _run_record(self, form: RecordForm, done: threading.Event) -> None:
        self._guard(done, lambda: self._record_runner(form, self._events, self.report))

    def _guard(self, done: threading.Event, run) -> None:
        try:
            run()
        except Exception as exc:
            logger.exception("示教会话失败")
            text = f"{type(exc).__name__}: {exc}"
            if len(text) > 500:
                text = text[:500] + "…"
            self.report(error=text)
        finally:
            with self._lock:
                if self._done is done:
                    self.phase = "idle"
                    self.mode = "idle"
            done.set()


def run_teleop(events: dict, report, leader_keeper: LeaderArmKeeper | None = None) -> None:
    cfg = _teleop_config()
    from lerobot.processor import make_default_processors
    from lerobot.robots import make_robot_from_config
    from lerobot.teleoperators import make_teleoperator_from_config
    from lerobot.utils.robot_utils import precise_sleep

    teleop = make_teleoperator_from_config(cfg.teleop)
    robot = make_robot_from_config(cfg.robot)
    teleop_action_processor, robot_action_processor, _observation = make_default_processors()
    teleop_on = robot_on = False
    try:
        report(phase="connecting")
        if leader_keeper is not None:
            leader_keeper.ensure_running(cfg.robot.arm_node_executable, cfg.robot.arm_node_mode)
        log_offset = leader_keeper.log_offset() if leader_keeper is not None else None
        teleop.connect()
        teleop_on = True
        robot.connect()
        robot_on = True
        _confirm_leader_handshake(robot, cfg, leader_keeper, log_offset)
        if events["exit_early"]:
            report(notice="已退出遥操")
            return
        report(phase="teleop")
        fps = max(int(cfg.fps), 1)
        warned = 0.0
        while not events["exit_early"]:
            started = time.perf_counter()
            observation = robot.get_observation()
            action = teleop.get_action()
            action = teleop_action_processor((action, observation))
            action = robot_action_processor((action, observation))
            robot.send_action(action)
            elapsed = time.perf_counter() - started
            if elapsed > 1 / fps and time.monotonic() - warned > 5:
                logger.warning("遥操循环 %.1f Hz，目标 %s Hz", 1 / elapsed, fps)
                warned = time.monotonic()
            precise_sleep(max(1 / fps - elapsed, 0.0))
        report(notice="已退出遥操")
    finally:
        _disconnect(teleop if teleop_on else None, robot if robot_on else None)


def run_record(form: RecordForm, events: dict, report, leader_keeper: LeaderArmKeeper | None = None) -> None:
    cfg = _record_config(form)
    from lerobot.datasets import (
        LeRobotDataset,
        VideoEncodingManager,
        aggregate_pipeline_dataset_features,
        create_initial_features,
    )
    from lerobot.processor import make_default_processors
    from lerobot.robots import make_robot_from_config
    from lerobot.scripts.lerobot_record import record_loop
    from lerobot.teleoperators import make_teleoperator_from_config
    from lerobot.utils.feature_utils import combine_feature_dicts

    repo_id = cfg.dataset.repo_id
    report(dataset_id=repo_id)
    robot = make_robot_from_config(cfg.robot)
    teleop = make_teleoperator_from_config(cfg.teleop)
    teleop_action_processor, robot_action_processor, robot_observation_processor = make_default_processors()
    features = combine_feature_dicts(
        aggregate_pipeline_dataset_features(
            pipeline=teleop_action_processor,
            initial_features=create_initial_features(action=robot.action_features),
            use_videos=cfg.dataset.video,
        ),
        aggregate_pipeline_dataset_features(
            pipeline=robot_observation_processor,
            initial_features=create_initial_features(observation=robot.observation_features),
            use_videos=cfg.dataset.video,
        ),
    )
    dataset = LeRobotDataset.create(
        repo_id,
        cfg.dataset.fps,
        **_dataset_create_kwargs(cfg, robot, features),
    )
    root = Path(dataset.root)
    report(dataset_id=repo_id, dataset_root=str(root))
    saved = False
    robot_on = teleop_on = False
    try:
        report(phase="connecting")
        if leader_keeper is not None:
            leader_keeper.ensure_running(cfg.robot.arm_node_executable, cfg.robot.arm_node_mode)
        log_offset = leader_keeper.log_offset() if leader_keeper is not None else None
        robot.connect()
        robot_on = True
        _confirm_leader_handshake(robot, cfg, leader_keeper, log_offset)
        teleop.connect()
        teleop_on = True
        if events["exit_early"]:
            report(notice="已断开，未保存")
            return
        report(phase="recording")
        with VideoEncodingManager(dataset):
            record_loop(
                robot=robot,
                events=events,
                fps=cfg.dataset.fps,
                teleop_action_processor=teleop_action_processor,
                robot_action_processor=robot_action_processor,
                robot_observation_processor=robot_observation_processor,
                dataset=dataset,
                teleop=teleop,
                control_time_s=form.duration_s,
                single_task=form.task,
                display_data=False,
            )
            timed_out = not stopped_by_user(events)
            if dataset.has_pending_frames():
                if timed_out:
                    report(phase="saving", announce="timeout", notice="录制时间到，正在保存")
                else:
                    report(phase="saving")
                dataset.save_episode()
                saved = True
                print(f"Dataset: {repo_id}", flush=True)
                print(f"Dataset root: {root}", flush=True)
                report(saved=True, notice=f"已保存 {repo_id}", dataset_id=repo_id, dataset_root=str(root))
            else:
                if timed_out:
                    report(announce="timeout", notice="录制时间到，没有采集到帧，未保存")
                else:
                    report(notice="没有采集到帧，未保存")
    finally:
        _stop_image_writer(dataset)
        try:
            dataset.finalize()
        except Exception:
            logger.exception("数据集收尾失败")
        if not saved:
            try:
                discard_unsaved(root, repo_id)
            except Exception:
                logger.exception("清理未保存数据集失败")
        _disconnect(teleop if teleop_on else None, robot if robot_on else None)


def stopped_by_user(events: dict) -> bool:
    return bool(events.get("stop_recording"))


def _teleop_config():
    import draccus
    from lerobot.scripts.lerobot_teleoperate import TeleoperateConfig

    _ensure_plugins()
    cfg = draccus.parse(config_class=TeleoperateConfig, args=_official_args("lerobot-teleoperate"))
    cfg.robot.auto_start_arm_node = False
    return cfg


def _dataset_create_kwargs(cfg, robot, features: dict) -> dict:
    cameras = getattr(robot, "cameras", {}) or {}
    kwargs = {
        "root": cfg.dataset.root,
        "robot_type": robot.name,
        "features": features,
        "use_videos": cfg.dataset.video,
        "image_writer_processes": cfg.dataset.num_image_writer_processes,
        "image_writer_threads": cfg.dataset.num_image_writer_threads_per_camera * len(cameras),
        "batch_encoding_size": cfg.dataset.video_encoding_batch_size,
        "encoder_threads": cfg.dataset.encoder_threads,
        "streaming_encoding": cfg.dataset.streaming_encoding,
        "encoder_queue_maxsize": cfg.dataset.encoder_queue_maxsize,
    }
    if hasattr(cfg.dataset, "rgb_encoder"):
        kwargs["rgb_encoder"] = cfg.dataset.rgb_encoder
    if hasattr(cfg.dataset, "depth_encoder"):
        kwargs["depth_encoder"] = cfg.dataset.depth_encoder
    if "rgb_encoder" not in kwargs and "depth_encoder" not in kwargs and hasattr(cfg.dataset, "camera_encoder"):
        kwargs["camera_encoder"] = cfg.dataset.camera_encoder
    return kwargs


def _record_config(form: RecordForm):
    import draccus
    from lerobot.scripts.lerobot_record import RecordConfig

    _ensure_plugins()
    args = [
        *_official_args("lerobot-record"),
        f"--dataset.repo_id={form.repo_id}",
        "--dataset.single_task=task",
        f"--dataset.fps={form.fps}",
        f"--dataset.episode_time_s={form.duration_s}",
        "--dataset.num_episodes=1",
        "--dataset.reset_time_s=0",
        "--dataset.push_to_hub=false",
        "--dataset.video=true",
        "--play_sounds=false",
        "--display_data=false",
    ]
    cfg = draccus.parse(config_class=RecordConfig, args=args)
    cfg.robot.auto_start_arm_node = False
    cfg.dataset.repo_id = form.repo_id
    cfg.dataset.single_task = form.task
    cfg.dataset.fps = form.fps
    cfg.dataset.episode_time_s = form.duration_s
    cfg.dataset.num_episodes = 1
    cfg.dataset.reset_time_s = 0
    cfg.dataset.push_to_hub = False
    cfg.dataset.video = True
    cfg.play_sounds = False
    cfg.display_data = False
    cfg.dataset.stamp_repo_id()
    return cfg


def _official_args(command: str) -> list[str]:
    """Apply the same leader-arm defaults the official command sets before parsing.

    ``lerobot-teleoperate`` marks the leader for teleop and sends handshake 20.
    Without that, ``/left/joint_states`` and ``/right/joint_states`` stay empty
    and ``get_action()`` reports missing keys.
    """
    from onero_h1_lerobot.native_cli import configure_for_command

    argv = [command, *_ROBOT_ARGS]
    configure_for_command(argv)
    return argv[1:]


def _publish_leader_handshake(robot, value: int) -> None:
    client = getattr(robot, "client", None)
    if client is None:
        return
    pub = getattr(client, "_pub_teleop_mode", None)
    ros = getattr(client, "ros", None)
    if pub is not None and ros is not None:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if pub.get_subscription_count() > 0:
                break
            time.sleep(0.1)
        msg = ros.Int32()
        msg.data = int(value)
        pub.publish(msg)
        return
    if hasattr(client, "publish_teleop_mode"):
        client.publish_teleop_mode(int(value), wait_s=2.0, repeats=1)


def _confirm_leader_handshake(
    robot,
    cfg,
    leader_keeper: LeaderArmKeeper | None,
    log_offset: int | None,
) -> None:
    if leader_keeper is None or not getattr(cfg.robot, "auto_enter_teleop", True):
        return
    confirmed = leader_keeper.wait_for_handshake(log_offset, timeout_s=1.0)
    if confirmed is not False:
        leader_keeper.mark_handshake_ok()
        return
    value = int(getattr(cfg.robot, "teleop_mode_enter_value", 20))
    for attempt in range(1, 4):
        logger.warning("主臂未确认收到遥操指令 %d，向主臂重试 (%d/3)", value, attempt)
        _publish_leader_handshake(robot, value)
        if leader_keeper.wait_for_handshake(log_offset, timeout_s=2.0):
            logger.info("主臂已确认收到遥操指令 %d，等待抬臂就绪", value)
            leader_keeper.mark_handshake_ok()
            delay = max(float(getattr(cfg.robot, "teleop_ready_delay_s", 3.0)), 0.0)
            if delay > 0:
                time.sleep(delay)
            return
    raise RuntimeError("示教臂未收到遥操指令 20，请检查主臂连接后重试。")


def _ensure_plugins() -> None:
    global _PLUGINS
    if _PLUGINS:
        return
    try:
        from lerobot.utils.import_utils import register_third_party_plugins
    except ImportError as exc:
        raise RuntimeError(
            "当前解释器没有官方 H1 环境。请先 source ~/h1_env.sh，再用该环境的 python 启动。"
        ) from exc
    register_third_party_plugins()
    _PLUGINS = True


def _stop_image_writer(dataset) -> None:
    writer = getattr(dataset, "writer", None)
    image_writer = getattr(writer, "image_writer", None) if writer is not None else None
    if image_writer is None:
        return
    try:
        image_writer.stop()
    except Exception:
        logger.exception("图像写入线程停止失败")


def _disconnect(teleop, robot) -> None:
    for device, label in ((teleop, "主臂"), (robot, "机器人")):
        if device is None:
            continue
        try:
            device.disconnect()
        except Exception:
            logger.exception("%s断开失败", label)


def _number(value, message: str) -> float:
    if isinstance(value, bool) or (isinstance(value, str) and not value.strip()):
        raise ValueError(message)
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(message) from None
    if number != number or number in (float("inf"), float("-inf")):
        raise ValueError(message)
    return number


def _id_piece(value: str) -> bool:
    if not value:
        return False
    return all(character.isalnum() or character in "._-" for character in value)
