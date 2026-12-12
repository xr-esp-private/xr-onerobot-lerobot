"""List and delete local LeRobot datasets. Recording writes under HF_LEROBOT_HOME.

This module is not named datasets.py. That name would hide the Hugging Face
datasets package, and lerobot-record then fails with
``cannot import name 'Dataset' from 'datasets'``.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

_CAMERA_ORDER = {"head": 0, "left": 1, "right": 2}
_CAMERA_LABELS = {"head": "头部", "left": "左", "right": "右"}


def dataset_home() -> Path:
    raw = os.environ.get("HF_LEROBOT_HOME", "").strip()
    return Path(raw).expanduser() if raw else Path.home() / "lerobot_datasets"


def list_datasets(home: Path | None = None) -> list[dict]:
    root = (home or dataset_home()).expanduser()
    rows = []
    if not root.is_dir():
        return rows
    for info in root.glob("*/*/meta/info.json"):
        dataset = info.parents[1]
        repo_id = f"{dataset.parent.name}/{dataset.name}"
        try:
            meta = json.loads(info.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            meta = {}
        if not isinstance(meta, dict):
            meta = {}
        fps = meta.get("fps")
        total_frames = meta.get("total_frames")
        duration_s = None
        if (
            isinstance(total_frames, (int, float))
            and not isinstance(total_frames, bool)
            and isinstance(fps, (int, float))
            and not isinstance(fps, bool)
            and total_frames > 0
            and fps > 0
        ):
            duration_s = round(total_frames / fps, 1)
        rows.append(
            {
                "repo_id": repo_id,
                "episodes": meta.get("total_episodes"),
                "total_frames": total_frames,
                "fps": fps,
                "duration_s": duration_s,
                "videos": _list_videos(dataset),
                "root": str(dataset),
                "updated_at": info.stat().st_mtime,
            }
        )
    rows.sort(key=lambda row: row["updated_at"], reverse=True)
    return rows[:50]


def delete_dataset(repo_id: str, home: Path | None = None) -> None:
    target = _dataset_dir(repo_id, home)
    shutil.rmtree(target)


def resolve_video_path(repo_id: str, rel_path: str, home: Path | None = None) -> Path:
    dataset = _dataset_dir(repo_id, home)
    if (
        not isinstance(rel_path, str)
        or not rel_path
        or "\\" in rel_path
        or rel_path.startswith("/")
        or not rel_path.lower().endswith(".mp4")
        or ".." in Path(rel_path).parts
    ):
        raise ValueError("没有找到这个视频。")
    videos_root = (dataset / "videos").resolve()
    target = (videos_root / rel_path).resolve()
    if videos_root not in target.parents or not target.is_file():
        raise ValueError("没有找到这个视频。")
    return target


def _dataset_dir(repo_id: str, home: Path | None = None) -> Path:
    user, name = _repo_parts(repo_id)
    root = (home or dataset_home()).expanduser().resolve()
    target = (root / user / name).resolve()
    if root != target and root not in target.parents:
        raise ValueError("不能删除这个数据集。")
    if not (target / "meta" / "info.json").is_file():
        raise ValueError("没有找到这份数据。")
    return target


def _list_videos(dataset: Path) -> list[dict]:
    videos_root = (dataset / "videos").resolve()
    if not videos_root.is_dir():
        return []
    items = []
    for path in sorted(videos_root.rglob("*.mp4")):
        resolved = path.resolve()
        if videos_root not in resolved.parents or not resolved.is_file():
            continue
        rel = resolved.relative_to(videos_root).as_posix()
        parts = rel.split("/")
        camera = parts[0]
        for part in parts:
            if part.startswith("observation.images."):
                camera = part[len("observation.images.") :]
                break
        items.append(
            {
                "camera": camera,
                "label": _CAMERA_LABELS.get(camera, camera),
                "path": rel,
                "size_bytes": resolved.stat().st_size,
            }
        )
    items.sort(key=lambda item: (_CAMERA_ORDER.get(item["camera"], 99), item["camera"], item["path"]))
    return items


def _repo_parts(repo_id: str) -> tuple[str, str]:
    if not isinstance(repo_id, str) or repo_id.count("/") != 1 or ".." in repo_id:
        raise ValueError("不能删除这个数据集。")
    user, name = repo_id.split("/", 1)
    if not _piece(user) or not _piece(name):
        raise ValueError("不能删除这个数据集。")
    return user, name


def _piece(value: str) -> bool:
    return bool(value) and all(character.isalnum() or character in "._-" for character in value)
