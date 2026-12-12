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
        rows.append(
            {
                "repo_id": repo_id,
                "episodes": meta.get("total_episodes"),
                "root": str(dataset),
                "updated_at": info.stat().st_mtime,
            }
        )
    rows.sort(key=lambda row: row["updated_at"], reverse=True)
    return rows[:50]


def delete_dataset(repo_id: str, home: Path | None = None) -> None:
    user, name = _repo_parts(repo_id)
    root = (home or dataset_home()).expanduser().resolve()
    target = (root / user / name).resolve()
    if root != target and root not in target.parents:
        raise ValueError("不能删除这个数据集。")
    if not (target / "meta" / "info.json").is_file():
        raise ValueError("没有找到这份数据。")
    shutil.rmtree(target)


def _repo_parts(repo_id: str) -> tuple[str, str]:
    if not isinstance(repo_id, str) or repo_id.count("/") != 1 or ".." in repo_id:
        raise ValueError("不能删除这个数据集。")
    user, name = repo_id.split("/", 1)
    if not _piece(user) or not _piece(name):
        raise ValueError("不能删除这个数据集。")
    return user, name


def _piece(value: str) -> bool:
    return bool(value) and all(character.isalnum() or character in "._-" for character in value)
