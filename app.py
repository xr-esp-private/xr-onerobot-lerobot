"""Local page for H1 teleop and one-episode recording.

Run on the teaching computer after `source ~/h1_env.sh`. The page only serves
this process; camera preview is a separate ROS subscriber.
"""

from __future__ import annotations

import argparse
import json
import logging
import socket
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import dataset_store
from cameras import ARM_KEYS, NAMES, CameraHub
from head_control import HeadController, default_head_status, parse_head_step
from session import LeaderArmKeeper, Session, SessionBusy, SessionIdle, parse_record_form

INDEX = Path(__file__).resolve().parent / "static" / "index.html"
SESSION: Session | None = None
HUB: CameraHub | None = None
HEAD: HeadController | None = None
logger = logging.getLogger("xr-onerobot")


class AppServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            self._send_bytes(200, INDEX.read_bytes(), "text/html; charset=utf-8")
            return
        if path == "/api/status":
            self._send_json(200, _status())
            return
        if path == "/api/datasets":
            rows = dataset_store.list_datasets()
            self._send_json(200, {"datasets": rows, "summary": dataset_store.summarize_datasets(rows)})
            return
        if path == "/api/datasets/download":
            params = parse_qs(parsed.query)
            all_flag = (params.get("all") or [""])[0].strip().lower() in ("1", "true", "yes")
            repo_ids = [item for item in params.get("repo_id", []) if item]
            self._handle_dataset_download(repo_ids, all_flag)
            return
        if path == "/api/datasets/video":
            params = parse_qs(parsed.query)
            repo_id = (params.get("repo_id") or [""])[0]
            rel_path = (params.get("path") or [""])[0]
            try:
                video_path = dataset_store.resolve_video_path(repo_id, rel_path)
            except ValueError as exc:
                self._send_json(404, {"ok": False, "error": str(exc)})
                return
            self._send_video(video_path)
            return
        marker = "/stream.mjpeg"
        prefix = "/api/cameras/"
        if path.startswith(prefix) and path.endswith(marker):
            name = path[len(prefix) : -len(marker)]
            if name in NAMES:
                self._stream(name)
                return
        self._send_json(404, {"ok": False, "error": "没有这个地址。"})

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        if path == "/api/datasets/download":
            try:
                repo_ids, all_flag = self._download_body()
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return
            self._handle_dataset_download(repo_ids, all_flag)
            return
        try:
            body = self._body()
            if path == "/api/teleop/start":
                self._send_json(200, {"ok": True, **SESSION.start_teleop()})
            elif path == "/api/teleop/stop":
                self._send_json(200, {"ok": True, **SESSION.stop_teleop()})
            elif path == "/api/record/start":
                form = parse_record_form(body)
                self._send_json(200, {"ok": True, **SESSION.start_record(form)})
            elif path == "/api/record/stop":
                self._send_json(200, {"ok": True, **SESSION.stop_record()})
            elif path == "/api/leader/release":
                self._send_json(200, {"ok": True, **SESSION.release_leader()})
            elif path == "/api/datasets/delete":
                if _recording():
                    raise ValueError("正在录制，先结束再删除。")
                dataset_store.delete_dataset(str(body.get("repo_id", "")))
                rows = dataset_store.list_datasets()
                self._send_json(200, {"ok": True, "datasets": rows, "summary": dataset_store.summarize_datasets(rows)})
            elif path == "/api/head/step":
                axis, delta_deg = parse_head_step(body)
                if HEAD is None:
                    raise RuntimeError("头部控制未初始化。")
                self._send_json(200, {"ok": True, "head": HEAD.step(axis, delta_deg)})
            elif path == "/api/head/center":
                if HEAD is None:
                    raise RuntimeError("头部控制未初始化。")
                self._send_json(200, {"ok": True, "head": HEAD.center()})
            else:
                self._send_json(404, {"ok": False, "error": "没有这个地址。"})
        except SessionBusy as exc:
            self._send_json(409, {"ok": False, "error": str(exc), **_status()})
        except SessionIdle as exc:
            self._send_json(409, {"ok": False, "error": str(exc), **_status()})
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
        except RuntimeError as exc:
            self._send_json(503, {"ok": False, "error": str(exc), **_status()})
        except TimeoutError as exc:
            self._send_json(504, {"ok": False, "error": str(exc), **_status()})
        except Exception as exc:
            logger.exception("请求失败")
            self._send_json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length > 65536:
            raise ValueError("请求太大。")
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            raise ValueError("请求格式不正确。") from None
        if not isinstance(data, dict):
            raise ValueError("请求格式不正确。")
        return data

    def _download_body(self) -> tuple[list[str], bool]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length > 65536:
            raise ValueError("请求太大。")
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            text = raw.decode("utf-8")
        except UnicodeError:
            raise ValueError("请求格式不正确。") from None
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype == "application/json":
            try:
                data = json.loads(text) if text.strip() else {}
            except json.JSONDecodeError:
                raise ValueError("请求格式不正确。") from None
            if not isinstance(data, dict):
                raise ValueError("请求格式不正确。")
            all_flag = bool(data.get("all", False))
            repo_ids = data.get("repo_ids")
            if repo_ids is None:
                repo_ids = [data["repo_id"]] if data.get("repo_id") else []
            if not isinstance(repo_ids, list):
                raise ValueError("请求格式不正确。")
            return [str(item) for item in repo_ids if item], all_flag
        params = parse_qs(text)
        all_flag = (params.get("all") or [""])[0].strip().lower() in ("1", "true", "yes")
        repo_ids = [item for item in params.get("repo_id", []) if item]
        return repo_ids, all_flag

    def _handle_dataset_download(self, repo_ids: list[str], download_all: bool) -> None:
        if _recording():
            self._send_json(409, {"ok": False, "error": "正在录制或保存，先结束后再下载。"})
            return
        if download_all:
            repo_ids = [row["repo_id"] for row in dataset_store.list_datasets()]
        try:
            targets = dataset_store.resolve_dataset_dirs(repo_ids)
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        filename = dataset_store.archive_filename([rid for rid, _ in targets])
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            dataset_store.write_datasets_zip(self.wfile, targets)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            return

    def _stream(self, name: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Pragma", "no-cache")
        self.end_headers()
        last_stamp = None
        last_frame = None
        last_sent = 0.0
        try:
            while True:
                latest = HUB.latest_jpeg(name) if HUB is not None else None
                now = time.monotonic()
                frame = None
                if latest is not None and latest[0] != last_stamp:
                    last_stamp = latest[0]
                    last_frame = latest[1]
                    frame = last_frame
                elif last_frame is not None and now - last_sent >= 0.5:
                    frame = last_frame
                if frame is not None:
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: ")
                    self.wfile.write(str(len(frame)).encode("ascii"))
                    self.wfile.write(b"\r\n\r\n")
                    self.wfile.write(frame)
                    self.wfile.write(b"\r\n")
                    self.wfile.flush()
                    last_sent = now
                else:
                    time.sleep(0.02)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            return

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_video(self, video_path: Path) -> None:
        total = video_path.stat().st_size
        range_header = self.headers.get("Range")
        status = 200
        start = 0
        end = max(total - 1, 0)
        if range_header:
            try:
                parsed_range = _parse_byte_range(range_header, total)
            except ValueError:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{total}")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if parsed_range is not None:
                start, end = parsed_range
                status = 206
        length = 0 if total == 0 else (end - start + 1)
        self.send_response(status)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        self.end_headers()
        if length <= 0:
            return
        try:
            with video_path.open("rb") as fh:
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(262144, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            return

    def log_message(self, fmt: str, *args) -> None:
        request = str(args[0]) if args else ""
        if (
            request.startswith("GET /api/cameras/")
            or request.startswith("GET /api/status")
            or request.startswith("GET /api/datasets/video")
        ):
            return
        logger.info("%s - %s", self.address_string(), fmt % args)


def _parse_byte_range(header: str, total: int) -> tuple[int, int] | None:
    text = header.strip()
    if not text:
        return None
    if not text.lower().startswith("bytes=") or "," in text:
        raise ValueError("不支持的字节范围。")
    spec = text[6:].strip()
    if "-" not in spec or total <= 0:
        raise ValueError("不支持的字节范围。")
    start_s, end_s = spec.split("-", 1)
    if not start_s:
        if not end_s.isdigit():
            raise ValueError("不支持的字节范围。")
        suffix = int(end_s)
        if suffix <= 0:
            raise ValueError("不支持的字节范围。")
        return max(total - suffix, 0), total - 1
    if not start_s.isdigit():
        raise ValueError("不支持的字节范围。")
    start = int(start_s)
    if start >= total:
        raise ValueError("字节范围越界。")
    if not end_s:
        return start, total - 1
    if not end_s.isdigit():
        raise ValueError("不支持的字节范围。")
    end = min(int(end_s), total - 1)
    if start > end:
        raise ValueError("字节范围无效。")
    return start, end


def _recording() -> bool:
    if SESSION is None:
        return False
    status = SESSION.status()
    return status.get("mode") == "record" and status.get("phase") != "idle"


def _status() -> dict:
    payload = SESSION.status() if SESSION is not None else {"phase": "idle"}
    payload["cameras"] = HUB.status() if HUB is not None else {"running": False, "error": "", "streams": {}}
    if HUB is not None:
        payload["joints"] = HUB.joints()
    else:
        payload["joints"] = {key: {"ok": False, "age_s": None, "positions": []} for key in ARM_KEYS}
    payload["head"] = HEAD.status() if HEAD is not None else default_head_status()
    return payload


def _lan_url(port: int) -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.168.3.1", 80))
        ip = sock.getsockname()[0]
    except OSError:
        ip = "192.168.3.32"
    finally:
        sock.close()
    return f"http://{ip}:{port}"


def _leader_joints_ok() -> bool:
    if HUB is None:
        return True
    joints = HUB.joints()
    return bool(joints.get("leader_left", {}).get("ok")) and bool(joints.get("leader_right", {}).get("ok"))


def main() -> None:
    global SESSION, HUB, HEAD
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="H1 示教录制网页")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    HUB = CameraHub()
    HUB.start()
    HEAD = HeadController()
    HEAD.start()
    SESSION = Session(leader_keeper=LeaderArmKeeper(health_check=_leader_joints_ok))
    server = AppServer((args.host, args.port), Handler)
    print(f"本机打开 http://127.0.0.1:{args.port}", flush=True)
    if args.host in ("0.0.0.0", "::"):
        print(f"局域网打开 {_lan_url(args.port)}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("正在停止。若正在保存，会等这一段写完。", flush=True)
        try:
            SESSION.request_stop()
            SESSION.wait()
        except KeyboardInterrupt:
            print("保存还在进行，进程会在写完后退出。", flush=True)
            SESSION.wait()
    finally:
        server.server_close()
        if SESSION is not None:
            SESSION.close()
        HEAD.close()
        HUB.close()


if __name__ == "__main__":
    main()
