"""List and delete local LeRobot datasets. Recording writes under HF_LEROBOT_HOME.

This module is not named datasets.py. That name would hide the Hugging Face
datasets package, and lerobot-record then fails with
``cannot import name 'Dataset' from 'datasets'``.
"""

from __future__ import annotations

import datetime
import io
import json
import os
import re
import shutil
import time
import zipfile
from pathlib import Path

_CAMERA_ORDER = {"head": 0, "left": 1, "right": 2}
_CAMERA_LABELS = {"head": "头部", "left": "左", "right": "右"}
_STORED_SUFFIXES = frozenset({".mp4", ".avi", ".mov", ".mkv", ".jpg", ".jpeg", ".png", ".gz", ".zip", ".parquet"})
_REPO_DATE_RE = re.compile(r"_(\d{4})(\d{2})(\d{2})_\d{6}$")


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
        updated_at = info.stat().st_mtime
        rows.append(
            {
                "repo_id": repo_id,
                "episodes": meta.get("total_episodes"),
                "total_frames": total_frames,
                "fps": fps,
                "duration_s": duration_s,
                "videos": _list_videos(dataset),
                "root": str(dataset),
                "updated_at": updated_at,
                "date": _dataset_date(repo_id, updated_at),
            }
        )
    rows.sort(key=lambda row: row["updated_at"], reverse=True)
    return rows


def summarize_datasets(rows: list[dict]) -> dict:
    counts: dict[str, int] = {}
    for row in rows:
        day = str(row.get("date") or "").strip()
        if not day:
            day = _dataset_date(str(row.get("repo_id", "")), float(row.get("updated_at") or 0.0))
        counts[day] = counts.get(day, 0) + 1
    return {
        "total": len(rows),
        "by_date": [{"date": day, "count": counts[day]} for day in sorted(counts, reverse=True)],
    }


def _dataset_date(repo_id: str, updated_at: float) -> str:
    match = _REPO_DATE_RE.search(repo_id)
    if match is not None:
        year, month, day = match.groups()
        try:
            datetime.date(int(year), int(month), int(day))
        except ValueError:
            pass
        else:
            return f"{year}-{month}-{day}"
    return time.strftime("%Y-%m-%d", time.localtime(updated_at))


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


def resolve_dataset_dirs(repo_ids: list[str], home: Path | None = None) -> list[tuple[str, Path]]:
    unique: list[str] = []
    seen: set[str] = set()
    for raw in repo_ids:
        repo_id = str(raw).strip()
        if not repo_id or repo_id in seen:
            continue
        seen.add(repo_id)
        unique.append(repo_id)
    if not unique:
        raise ValueError("请至少选择一条数据。")
    return [(repo_id, _dataset_dir(repo_id, home)) for repo_id in unique]


def archive_filename(repo_ids: list[str], now: time.struct_time | None = None) -> str:
    if len(repo_ids) == 1:
        user, name = _repo_parts(repo_ids[0])
        return f"{user}__{name}.zip"
    stamp = time.strftime("%Y%m%d_%H%M%S", now or time.localtime())
    return f"lerobot_datasets_{len(repo_ids)}items_{stamp}.zip"


class _NonSeekableWriter(io.RawIOBase):
    def __init__(self, out):
        self._out = out

    def writable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def write(self, data) -> int:
        self._out.write(data)
        return len(data)

    def flush(self) -> None:
        self._out.flush()


def write_datasets_zip(output_stream, datasets: list[tuple[str, Path]]) -> None:
    writer = _NonSeekableWriter(output_stream)
    with zipfile.ZipFile(writer, mode="w", allowZip64=True) as zf:
        for repo_id, dataset_dir in datasets:
            root = dataset_dir.resolve()
            for entry in sorted(root.rglob("*")):
                resolved = entry.resolve()
                if root not in resolved.parents or not resolved.is_file():
                    continue
                rel = resolved.relative_to(root).as_posix()
                st = resolved.stat()
                dt = time.localtime(st.st_mtime)[:6]
                if dt[0] < 1980:
                    dt = (1980, 1, 1, 0, 0, 0)
                zinfo = zipfile.ZipInfo(f"{repo_id}/{rel}", date_time=dt)
                zinfo.compress_type = (
                    zipfile.ZIP_STORED if resolved.suffix.lower() in _STORED_SUFFIXES else zipfile.ZIP_DEFLATED
                )
                with zf.open(zinfo, "w", force_zip64=st.st_size >= (1 << 31)) as dst, resolved.open("rb") as src:
                    while True:
                        chunk = src.read(262144)
                        if not chunk:
                            break
                        dst.write(chunk)
    writer.flush()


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
