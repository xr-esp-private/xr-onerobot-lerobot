import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path

import cameras
import datasets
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
        for text in ("结束并保存", "进入遥操", "开始录制", "示教臂 左", "整机 右", "删除", "录制时间到，正在保存"):
            self.assertIn(text, html)


class DatasetTests(unittest.TestCase):
    def test_lists_and_deletes_only_a_real_dataset(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            root = home / "my" / "test_1"
            (root / "meta").mkdir(parents=True)
            (root / "meta" / "info.json").write_text(json.dumps({"total_episodes": 2}), encoding="utf-8")
            (home / "notes.txt").write_text("keep", encoding="utf-8")
            rows = datasets.list_datasets(home)
            self.assertEqual(rows[0]["repo_id"], "my/test_1")
            self.assertEqual(rows[0]["episodes"], 2)
            with self.assertRaises(ValueError):
                datasets.delete_dataset("../notes.txt", home)
            datasets.delete_dataset("my/test_1", home)
            self.assertFalse(root.exists())
            self.assertTrue((home / "notes.txt").exists())

    def test_timeout_is_not_a_manual_stop(self):
        self.assertFalse(session.stopped_by_user({"stop_recording": False}))
        self.assertTrue(session.stopped_by_user({"stop_recording": True}))


if __name__ == "__main__":
    unittest.main()
