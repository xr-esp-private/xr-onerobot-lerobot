import importlib.util
import inspect
import json
import math
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import app
import cameras
import dataset_store
import head_control
import session


class ParseTests(unittest.TestCase):
    def test_accepts_the_form_used_on_the_page(self):
        form = session.parse_record_form(
            {"duration_s": 30, "task": "pick cup", "repo_id": "my/test", "fps": "30"}
        )
        self.assertEqual(form.duration_s, 30)
        self.assertEqual(form.task, "pick cup")
        self.assertEqual(form.repo_id, "my/test")
        self.assertEqual(form.fps, 30)

    def test_rejects_missing_task_and_bad_duration(self):
        with self.assertRaises(ValueError):
            session.parse_record_form({"duration_s": 30, "task": "  ", "repo_id": "my/test"})
        with self.assertRaises(ValueError):
            session.parse_record_form({"duration_s": 0, "task": "pick cup"})
        with self.assertRaises(ValueError):
            session.parse_record_form({"duration_s": 30, "task": "pick cup", "repo_id": "my/test/extra"})

    def test_discard_only_the_unsaved_dataset_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "my" / "test_1"
            root.mkdir(parents=True)
            (root / "meta.json").write_text("{}", encoding="utf-8")
            parent = root.parent
            session.discard_unsaved(parent, "my/test_1")
            self.assertTrue(parent.exists())
            session.discard_unsaved(root, "my/test_1")
            self.assertFalse(root.exists())


class SessionTests(unittest.TestCase):
    def test_stop_waits_until_the_episode_is_saved(self):
        saved = {}

        def runner(form, events, report):
            report(phase="recording", dataset_id="my/test_1")
            while not events["exit_early"]:
                time.sleep(0.01)
            report(phase="saving")
            time.sleep(0.05)
            saved["ok"] = True
            report(saved=True, dataset_id="my/test_1", notice="已保存 my/test_1")

        desk = session.Session(record_runner=runner)
        form = session.parse_record_form({"duration_s": 30, "task": "pick cup", "repo_id": "my/test"})
        desk.start_record(form)
        deadline = time.monotonic() + 2
        while desk.status()["phase"] != "recording" and time.monotonic() < deadline:
            time.sleep(0.01)
        status = desk.stop_record(timeout=2)
        self.assertTrue(saved["ok"])
        self.assertTrue(status["saved"])
        self.assertEqual(status["phase"], "idle")
        self.assertEqual(status["dataset_id"], "my/test_1")

    def test_cancel_before_frames_does_not_mark_saved(self):
        def runner(form, events, report):
            report(phase="connecting")
            time.sleep(0.2)
            if events["exit_early"]:
                report(notice="已断开，未保存")
                return
            report(phase="recording")

        desk = session.Session(record_runner=runner)
        form = session.parse_record_form({"duration_s": 30, "task": "pick cup"})
        desk.start_record(form)
        status = desk.stop_record(timeout=2)
        self.assertFalse(status["saved"])
        self.assertEqual(status["notice"], "已断开，未保存")
        self.assertEqual(status["phase"], "idle")

    def test_second_start_is_rejected_while_busy(self):
        started = threading.Event()

        def runner(form, events, report):
            report(phase="recording")
            started.set()
            while not events["exit_early"]:
                time.sleep(0.01)

        desk = session.Session(record_runner=runner)
        form = session.parse_record_form({"duration_s": 30, "task": "pick cup"})
        desk.start_record(form)
        self.assertTrue(started.wait(2))
        with self.assertRaises(session.SessionBusy):
            desk.start_record(form)
        desk.stop_record(timeout=2)


class CameraTopicTests(unittest.TestCase):
    def test_default_topics(self):
        previous = os.environ.pop("XR_CAMERA_TOPICS", None)
        try:
            mapping = cameras.topic_map()
        finally:
            if previous is not None:
                os.environ["XR_CAMERA_TOPICS"] = previous
        self.assertEqual(mapping["head"], "/head/camera/rgb")
        self.assertEqual(mapping["left"], "/left/camera/rgb")
        self.assertEqual(mapping["right"], "/right/camera/rgb")

    def test_page_exposes_the_three_controls(self):
        html = (Path(__file__).resolve().parent / "static" / "index.html").read_text(encoding="utf-8")
        for text in (
            "结束并保存",
            "进入遥操",
            "开始录制",
            "示教臂 左",
            "整机 右",
            "删除",
            "录制时间到，正在保存",
            "头部调整",
            "抬头 +5°",
            "低头 -5°",
            "左转 +5°",
            "右转 -5°",
            "回正 0°",
            "readMjpeg",
            "createImageBitmap",
            "回放",
            "player-dialog",
            "释放示教臂",
            "/api/leader/release",
            'id="duration" name="duration_s" type="number" min="1" max="3600" step="1" value="300"',
        ):
            self.assertIn(text, html)


class HeadControlTests(unittest.TestCase):
    def test_pitch_steps_publish_only_pitch_and_clamp(self):
        sent = []
        clock = [0.0]
        ctrl = head_control.HeadController(
            publisher=lambda names, pos: sent.append((names, pos)),
            clock=lambda: clock[0],
        )

        st = ctrl.step("pitch", 5)
        self.assertEqual(st["pitch_deg"], 5.0)
        self.assertEqual(sent[-1][0], [head_control.PITCH_JOINT])
        self.assertAlmostEqual(sent[-1][1][0], math.radians(5.0))

        st = ctrl.step("pitch", -5)
        self.assertEqual(st["pitch_deg"], 0.0)
        self.assertEqual(sent[-1][0], [head_control.PITCH_JOINT])
        self.assertAlmostEqual(sent[-1][1][0], 0.0)

        for _ in range(7):
            ctrl.step("pitch", 5)
        self.assertEqual(ctrl.status()["pitch_deg"], 28.0)
        self.assertAlmostEqual(sent[-1][1][0], math.radians(28.0))

        for _ in range(15):
            ctrl.step("pitch", -5)
        self.assertEqual(ctrl.status()["pitch_deg"], -28.0)
        self.assertAlmostEqual(sent[-1][1][0], math.radians(-28.0))

    def test_yaw_steps_publish_only_yaw_and_clamp(self):
        sent = []
        ctrl = head_control.HeadController(
            publisher=lambda names, pos: sent.append((names, pos)),
        )

        st = ctrl.step("yaw", 5)
        self.assertEqual(st["yaw_deg"], 5.0)
        self.assertEqual(sent[-1][0], [head_control.YAW_JOINT])
        self.assertAlmostEqual(sent[-1][1][0], math.radians(5.0))

        for _ in range(20):
            ctrl.step("yaw", 5)
        self.assertEqual(ctrl.status()["yaw_deg"], 90.0)
        self.assertAlmostEqual(sent[-1][1][0], math.radians(90.0))

        for _ in range(40):
            ctrl.step("yaw", -5)
        self.assertEqual(ctrl.status()["yaw_deg"], -90.0)
        self.assertAlmostEqual(sent[-1][1][0], math.radians(-90.0))

    def test_rapid_steps_accumulate_then_sync_from_fresh_feedback(self):
        sent = []
        clock = [10.0]
        ctrl = head_control.HeadController(
            publisher=lambda names, pos: sent.append((names, pos)),
            clock=lambda: clock[0],
        )

        ctrl.update_feedback(pitch_deg=3.0, yaw_deg=-2.0)
        st = ctrl.step("pitch", 5)
        self.assertEqual(st["pitch_deg"], 8.0)

        clock[0] = 10.2
        ctrl.update_feedback(pitch_deg=4.0)
        st = ctrl.step("pitch", 5)
        self.assertEqual(st["pitch_deg"], 13.0)

        clock[0] = 13.0
        ctrl.update_feedback(pitch_deg=11.0, yaw_deg=-2.0)
        st = ctrl.step("pitch", -5)
        self.assertEqual(st["pitch_deg"], 6.0)
        self.assertAlmostEqual(sent[-1][1][0], math.radians(6.0))

    def test_center_publishes_both_joints_at_zero(self):
        sent = []
        ctrl = head_control.HeadController(
            publisher=lambda names, pos: sent.append((names, pos)),
        )
        ctrl.step("pitch", 5)
        ctrl.step("yaw", -5)
        st = ctrl.center()
        self.assertEqual(st["pitch_deg"], 0.0)
        self.assertEqual(st["yaw_deg"], 0.0)
        self.assertEqual(sent[-1][0], [head_control.PITCH_JOINT, head_control.YAW_JOINT])
        self.assertEqual(sent[-1][1], [0.0, 0.0])

    def test_rejects_invalid_step_inputs(self):
        for bad in (
            {"axis": "roll", "delta_deg": 5},
            {"axis": "pitch", "delta_deg": 0},
            {"axis": "yaw", "delta_deg": 35},
            {"axis": "pitch", "delta_deg": True},
            {"axis": "pitch", "delta_deg": ""},
        ):
            with self.assertRaises(ValueError):
                head_control.parse_head_step(bad)


class DatasetTests(unittest.TestCase):
    def test_lists_and_deletes_only_a_real_dataset(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            root = home / "my" / "test_1"
            (root / "meta").mkdir(parents=True)
            (root / "meta" / "info.json").write_text(json.dumps({"total_episodes": 2}), encoding="utf-8")
            (home / "notes.txt").write_text("keep", encoding="utf-8")
            rows = dataset_store.list_datasets(home)
            self.assertEqual(rows[0]["repo_id"], "my/test_1")
            self.assertEqual(rows[0]["episodes"], 2)
            with self.assertRaises(ValueError):
                dataset_store.delete_dataset("../notes.txt", home)
            dataset_store.delete_dataset("my/test_1", home)
            self.assertFalse(root.exists())
            self.assertTrue((home / "notes.txt").exists())

    def test_timeout_is_not_a_manual_stop(self):
        self.assertFalse(session.stopped_by_user({"stop_recording": False}))
        self.assertTrue(session.stopped_by_user({"stop_recording": True}))

    def test_lists_videos_and_resolves_safe_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            root = home / "my" / "test_1"
            (root / "meta").mkdir(parents=True)
            (root / "meta" / "info.json").write_text(
                json.dumps({"total_episodes": 1, "total_frames": 300, "fps": 30}),
                encoding="utf-8",
            )
            for cam in ("right", "left", "head"):
                vdir = root / "videos" / f"observation.images.{cam}" / "chunk-000"
                vdir.mkdir(parents=True)
                (vdir / "file-000.mp4").write_bytes(b"mp4-" + cam.encode("ascii"))

            rows = dataset_store.list_datasets(home)
            self.assertEqual(rows[0]["duration_s"], 10.0)
            self.assertEqual([item["camera"] for item in rows[0]["videos"]], ["head", "left", "right"])
            resolved = dataset_store.resolve_video_path(
                "my/test_1", "observation.images.head/chunk-000/file-000.mp4", home
            )
            self.assertEqual(resolved.read_bytes(), b"mp4-head")

            for bad_path in (
                "../meta/info.json",
                "/etc/passwd",
                "observation.images.head/chunk-000/file-000.txt",
                "missing.mp4",
            ):
                with self.assertRaises(ValueError):
                    dataset_store.resolve_video_path("my/test_1", bad_path, home)

    def test_video_http_endpoint_supports_range_requests(self):
        payload = b"0123456789abcdef" * 4
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            root = home / "my" / "test_1"
            (root / "meta").mkdir(parents=True)
            (root / "meta" / "info.json").write_text(
                json.dumps({"total_episodes": 1, "total_frames": 60, "fps": 30}),
                encoding="utf-8",
            )
            rel = "observation.images.head/chunk-000/file-000.mp4"
            vfile = root / "videos" / rel
            vfile.parent.mkdir(parents=True)
            vfile.write_bytes(payload)

            previous = os.environ.get("HF_LEROBOT_HOME")
            os.environ["HF_LEROBOT_HOME"] = str(home)
            server = app.AppServer(("127.0.0.1", 0), app.Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{server.server_address[1]}/api/datasets/video"
                url = f"{base}?repo_id=my/test_1&path={rel}"
                with urllib.request.urlopen(url) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers["Content-Type"], "video/mp4")
                    self.assertEqual(resp.headers["Accept-Ranges"], "bytes")
                    self.assertEqual(resp.read(), payload)

                req = urllib.request.Request(url, headers={"Range": "bytes=4-13"})
                with urllib.request.urlopen(req) as resp:
                    self.assertEqual(resp.status, 206)
                    self.assertEqual(resp.headers["Content-Range"], "bytes 4-13/64")
                    self.assertEqual(resp.headers["Content-Length"], "10")
                    self.assertEqual(resp.read(), b"456789abcd")

                bad_range = urllib.request.Request(url, headers={"Range": "bytes=999-1000"})
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad_range)
                self.assertEqual(ctx.exception.code, 416)

                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"{base}?repo_id=my/test_1&path=../meta/info.json")
                self.assertEqual(ctx.exception.code, 404)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)
                if previous is None:
                    os.environ.pop("HF_LEROBOT_HOME", None)
                else:
                    os.environ["HF_LEROBOT_HOME"] = previous


class RecordConfigTests(unittest.TestCase):
    def test_dataset_create_kwargs_handles_modern_and_legacy_encoders(self):
        robot = SimpleNamespace(name="onero_h1", cameras={"head": None, "left": None, "right": None})
        modern_cfg = SimpleNamespace(
            dataset=SimpleNamespace(
                root=None,
                video=True,
                num_image_writer_processes=0,
                num_image_writer_threads_per_camera=4,
                video_encoding_batch_size=1,
                rgb_encoder="rgb_enc",
                depth_encoder="depth_enc",
                encoder_threads=None,
                streaming_encoding=False,
                encoder_queue_maxsize=30,
            )
        )
        kwargs = session._dataset_create_kwargs(modern_cfg, robot, {"obs": {}})
        self.assertEqual(kwargs["image_writer_threads"], 12)
        self.assertEqual(kwargs["rgb_encoder"], "rgb_enc")
        self.assertEqual(kwargs["depth_encoder"], "depth_enc")
        self.assertNotIn("camera_encoder", kwargs)

        legacy_cfg = SimpleNamespace(
            dataset=SimpleNamespace(
                root=None,
                video=True,
                num_image_writer_processes=0,
                num_image_writer_threads_per_camera=4,
                video_encoding_batch_size=1,
                camera_encoder="cam_enc",
                encoder_threads=None,
                streaming_encoding=False,
                encoder_queue_maxsize=30,
            )
        )
        legacy_kwargs = session._dataset_create_kwargs(legacy_cfg, robot, {"obs": {}})
        self.assertEqual(legacy_kwargs["camera_encoder"], "cam_enc")
        self.assertNotIn("rgb_encoder", legacy_kwargs)

    @unittest.skipIf(
        importlib.util.find_spec("draccus") is None or importlib.util.find_spec("lerobot") is None,
        "requires official lerobot environment",
    )
    def test_record_config_parses_with_official_lerobot(self):
        from lerobot.datasets import LeRobotDataset

        task = 'Flatten: [cloth], "test"'
        form = session.parse_record_form(
            {"duration_s": 12, "task": task, "repo_id": "xrrobot/fold", "fps": 20}
        )
        cfg = session._record_config(form)
        self.assertTrue(cfg.dataset.repo_id.startswith("xrrobot/fold_"))
        self.assertEqual(cfg.dataset.single_task, task)
        self.assertEqual(cfg.dataset.fps, 20)
        self.assertEqual(cfg.dataset.episode_time_s, 12)
        self.assertEqual(cfg.dataset.num_episodes, 1)
        self.assertFalse(cfg.dataset.push_to_hub)
        self.assertFalse(cfg.robot.auto_start_arm_node)

        robot = SimpleNamespace(name="onero_h1", cameras={"head": None, "left": None, "right": None})
        kwargs = session._dataset_create_kwargs(cfg, robot, {})
        sig = inspect.signature(LeRobotDataset.create)
        for key in kwargs:
            self.assertIn(key, sig.parameters)


class LeaderArmKeeperTests(unittest.TestCase):
    def test_keeper_reuses_live_launcher_restarts_on_exit_and_releases(self):
        created = []

        class FakeProc:
            def __init__(self):
                self.rc = None

            def poll(self):
                return self.rc

        class FakeLauncher:
            def __init__(self, executable, mode):
                self.executable = executable
                self.mode = mode
                self.started = False
                self.log_available = True
                self.starts = 0
                self.stops = 0
                self.waited = []
                self._process = None

            def start(self):
                self.starts += 1
                self.started = True
                self._process = FakeProc()
                return True

            def wait_for_log_markers(self, markers, start_offset, timeout_s):
                self.waited.append((markers, start_offset, timeout_s))
                return True

            def stop(self):
                self.stops += 1
                self.started = False
                if self._process is not None:
                    self._process.rc = 0

        def factory(executable, mode):
            launcher = FakeLauncher(executable, mode)
            created.append(launcher)
            return launcher

        keeper = session.LeaderArmKeeper(launcher_factory=factory, ready_timeout_s=1.0)
        self.assertFalse(keeper.is_alive())
        self.assertTrue(keeper.ensure_running("arm_record_node", "teleop"))
        self.assertTrue(keeper.is_alive())
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].waited[0][0], ("Ready to Run...",))

        self.assertTrue(keeper.ensure_running("arm_record_node", "teleop"))
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].starts, 1)

        created[0]._process.rc = 1
        self.assertFalse(keeper.is_alive())
        self.assertTrue(keeper.ensure_running("arm_record_node", "teleop"))
        self.assertEqual(len(created), 2)
        self.assertTrue(keeper.is_alive())

        self.assertTrue(keeper.release())
        self.assertEqual(created[1].stops, 1)
        self.assertFalse(keeper.is_alive())
        self.assertFalse(keeper.release())

    def test_session_release_leader_requires_idle_and_updates_status(self):
        class FakeLauncher:
            def __init__(self):
                self.started = False
                self.log_available = False
                self._process = None
                self.stops = 0

            def start(self):
                self.started = True
                self._process = SimpleNamespace(poll=lambda: None)
                return True

            def stop(self):
                self.stops += 1
                self.started = False
                self._process = SimpleNamespace(poll=lambda: 0)

        launcher = FakeLauncher()
        keeper = session.LeaderArmKeeper(launcher_factory=lambda exe, mode: launcher)
        keeper.ensure_running()

        started = threading.Event()
        release_evt = threading.Event()

        def runner(form, events, report):
            report(phase="recording")
            started.set()
            release_evt.wait(2)

        desk = session.Session(record_runner=runner, leader_keeper=keeper)
        self.assertTrue(desk.status()["leader_hold"])
        form = session.parse_record_form({"duration_s": 30, "task": "pick cup"})
        desk.start_record(form)
        self.assertTrue(started.wait(2))
        with self.assertRaises(session.SessionBusy):
            desk.release_leader()
        release_evt.set()
        desk.stop_record(timeout=2)

        status = desk.release_leader()
        self.assertFalse(status["leader_hold"])
        self.assertEqual(status["notice"], "已释放示教臂")
        self.assertEqual(launcher.stops, 1)

        status_again = desk.release_leader()
        self.assertFalse(status_again["leader_hold"])
        self.assertEqual(status_again["notice"], "示教臂当前未运行")


if __name__ == "__main__":
    unittest.main()
