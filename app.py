#!/usr/bin/env python3
"""Local browser UI for the yt-dlp caption queue.

The server only listens on 127.0.0.1. It launches the existing CLI as a child
process, streams its combined stdout/stderr to the browser, and never sends a
channel URL or local file paths to any third-party service.
"""

from __future__ import annotations

import json
import csv
import subprocess
import sys
import threading
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

import yt_captions


ROOT = Path(__file__).resolve().parent
STATIC_ROOT = ROOT / "web"
OUTPUT_ROOT = ROOT / "data"
MAX_LOG_LINES = 2_000


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def bounded_int(value: Any, name: str, minimum: int, maximum: int, default: int) -> int:
    if value in (None, ""):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a whole number.") from exc
    if not minimum <= parsed <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}.")
    return parsed


def bounded_float(value: Any, name: str, minimum: float, maximum: float, default: float) -> float:
    if value in (None, ""):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a number.") from exc
    if not minimum <= parsed <= maximum:
        raise ValueError(f"{name} must be between {minimum:g} and {maximum:g}.")
    return parsed


def build_command(payload: dict[str, Any]) -> tuple[list[str], Path, Path]:
    """Turn a bounded UI request into a safe argv list (never a shell string)."""
    action = str(payload.get("action") or "")
    if action not in {"discover", "sync", "download", "download_all"}:
        raise ValueError("Choose discover, sync, download, or download_all.")
    channel_url = str(payload.get("channel_url") or "")
    canonical = yt_captions.normalize_channel_url(channel_url)
    manifest = yt_captions.manifest_path(canonical, OUTPUT_ROOT)
    cli_action = "download" if action == "download_all" else action
    command = [sys.executable, str(ROOT / "yt_captions.py"), cli_action, canonical, "--output-root", str(OUTPUT_ROOT)]
    if payload.get("verbose"):
        command.append("--verbose")
    if action == "sync":
        command += ["--sync-lookback", str(bounded_int(payload.get("sync_lookback"), "Sync lookback", 1, 500, 50))]
    if cli_action == "download":
        if action == "download_all":
            if not manifest.exists():
                raise ValueError("No saved queue for this channel. Run discover first.")
            retry_failed = bool(payload.get("retry_failed"))
            eligible_statuses = {yt_captions.PENDING, yt_captions.PROCESSING}
            if retry_failed:
                eligible_statuses.add(yt_captions.FAILED)
            all_limit = sum(1 for row in yt_captions.load_manifest(manifest) if row["status"] in eligible_statuses)
            if not all_limit:
                raise ValueError("No pending subtitle jobs for this channel.")
            command += ["--limit", str(all_limit)]
        else:
            command += ["--limit", str(bounded_int(payload.get("limit"), "Batch size", 1, 100, 1))]
        command += ["--workers", str(bounded_int(payload.get("workers"), "Workers", 1, 10, 1))]
        languages = str(payload.get("languages") or "en").strip()
        if not languages:
            raise ValueError("Caption languages cannot be empty.")
        command += ["--languages", languages]
        command += ["--request-delay", str(bounded_float(payload.get("request_delay"), "Request delay", 0, 60, 2.0))]
        if payload.get("retry_failed"):
            command.append("--retry-failed")
    return command, manifest, manifest.parent / "captions"


def channel_summary(channel_url: str) -> dict[str, Any]:
    canonical = yt_captions.normalize_channel_url(channel_url)
    manifest = yt_captions.manifest_path(canonical, OUTPUT_ROOT)
    return manifest_summary(manifest, canonical)


def manifest_summary(manifest: Path, channel_url: str) -> dict[str, Any]:
    rows = yt_captions.load_manifest(manifest)
    counts = Counter(row["status"] for row in rows)
    return {
        "channel_url": channel_url,
        "folder_name": manifest.parent.name,
        "channel_directory": str(manifest.parent),
        "manifest_path": str(manifest),
        "captions_path": str(manifest.parent / "captions"),
        "logs_path": str(OUTPUT_ROOT / "runs"),
        "total": len(rows),
        "counts": {status: counts[status] for status in ("pending", "processing", "complete", "no_captions", "failed")},
    }


def inferred_channel_url(folder_name: str) -> str:
    label, _separator, _digest = folder_name.rpartition("-")
    label = label or folder_name
    if label.startswith("UC") and len(label) == 24:
        return f"https://www.youtube.com/channel/{label}"
    return f"https://www.youtube.com/@{label}"


def saved_manifest(folder_name: str) -> Path:
    if not folder_name or Path(folder_name).name != folder_name:
        raise ValueError("Invalid saved channel folder.")
    manifest = (OUTPUT_ROOT / folder_name / "videos.csv").resolve()
    if OUTPUT_ROOT.resolve() not in manifest.parents or not manifest.is_file():
        raise ValueError("Saved channel not found.")
    return manifest


def saved_channel_url(channel_directory: Path) -> str:
    metadata = channel_directory / "channel.csv"
    if metadata.is_file():
        with metadata.open("r", encoding="utf-8-sig", newline="") as handle:
            row = next(iter(csv.DictReader(handle)), None)
        if row and row.get("channel_url"):
            return yt_captions.normalize_channel_url(row["channel_url"])
    return inferred_channel_url(channel_directory.name)


def saved_channel_summary(folder_name: str) -> dict[str, Any]:
    manifest = saved_manifest(folder_name)
    return manifest_summary(manifest, saved_channel_url(manifest.parent))


def list_saved_channels() -> list[dict[str, Any]]:
    channels: list[dict[str, Any]] = []
    if not OUTPUT_ROOT.exists():
        return channels
    for manifest in OUTPUT_ROOT.glob("*/videos.csv"):
        try:
            summary = manifest_summary(manifest, saved_channel_url(manifest.parent))
        except ValueError:
            continue
        summary["label"] = manifest.parent.name.rsplit("-", 1)[0]
        summary["updated_at"] = datetime.fromtimestamp(manifest.stat().st_mtime, timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        channels.append(summary)
    return sorted(channels, key=lambda item: item["updated_at"], reverse=True)


def downloaded_captions(folder_name: str, limit: int = 30) -> list[dict[str, Any]]:
    manifest = saved_manifest(folder_name)
    channel_dir = manifest.parent.resolve()
    rows = [row for row in yt_captions.load_manifest(manifest) if row["status"] == yt_captions.COMPLETE]
    rows.sort(key=lambda row: row["last_attempt_at"], reverse=True)
    downloads: list[dict[str, Any]] = []
    for row in rows[:limit]:
        relative_path = Path(row["caption_path"])
        candidate = (channel_dir / relative_path).resolve()
        if channel_dir not in candidate.parents or not candidate.is_dir():
            continue
        tracks: list[dict[str, str]] = []
        for track_type in ("manual", "auto"):
            for caption in sorted((candidate / track_type).glob("*.vtt")):
                if caption.is_file():
                    tracks.append(
                        {
                            "track_type": track_type,
                            "name": caption.name,
                            "url": "/api/caption-files/" + "/".join(
                                quote(part, safe="") for part in (folder_name, row["video_id"], track_type, caption.name)
                            ),
                        }
                    )
        if tracks:
            downloads.append({"video_id": row["video_id"], "title": row["title"], "video_url": row["url"], "tracks": tracks})
    return downloads


@dataclass
class ActiveRun:
    run_id: str
    command: list[str]
    manifest_path: Path
    captions_path: Path
    log_path: Path
    process: subprocess.Popen[str]
    started_at: str = field(default_factory=utc_now)
    completed_at: str | None = None
    return_code: int | None = None
    logs: list[str] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def append(self, line: str) -> None:
        with self.lock:
            clean_line = line.rstrip("\n")
            self.logs.append(clean_line)
            if len(self.logs) > MAX_LOG_LINES:
                del self.logs[: len(self.logs) - MAX_LOG_LINES]
            with self.log_path.open("a", encoding="utf-8") as handle:
                handle.write(clean_line + "\n")

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            running = self.process.poll() is None
            return {
                "run_id": self.run_id,
                "running": running,
                "started_at": self.started_at,
                "completed_at": self.completed_at,
                "return_code": self.return_code,
                "logs": list(self.logs),
                "manifest_path": str(self.manifest_path),
                "captions_path": str(self.captions_path),
                "log_path": str(self.log_path),
            }


RUNS: dict[str, ActiveRun] = {}
RUNS_LOCK = threading.Lock()


def has_active_run() -> bool:
    with RUNS_LOCK:
        return any(run.process.poll() is None for run in RUNS.values())


def watch_run(run: ActiveRun) -> None:
    assert run.process.stdout is not None
    for line in run.process.stdout:
        run.append(line)
    return_code = run.process.wait()
    with run.lock:
        run.return_code = return_code
        run.completed_at = utc_now()
    run.append(f"[server] Process finished with exit code {return_code}.")


def start_run(payload: dict[str, Any]) -> ActiveRun:
    if has_active_run():
        raise RuntimeError("A task is already running. Wait for it to finish before starting another one.")
    command, manifest, captions = build_command(payload)
    run_id = uuid.uuid4().hex[:12]
    log_path = OUTPUT_ROOT / "runs" / f"{run_id}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    process = subprocess.Popen(
        command,
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    run = ActiveRun(run_id=run_id, command=command, manifest_path=manifest, captions_path=captions, log_path=log_path, process=process)
    run.append("[server] " + " ".join(command))
    with RUNS_LOCK:
        RUNS[run.run_id] = run
    threading.Thread(target=watch_run, args=(run,), daemon=True).start()
    return run


class AppHandler(BaseHTTPRequestHandler):
    server_version = "CaptionQueue/1.0"

    def log_message(self, _format: str, *_args: Any) -> None:
        # Request logging is shown in the browser task stream, not duplicated in the terminal.
        return

    def send_json(self, payload: dict[str, Any], status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length > 20_000:
            raise ValueError("Request is too large.")
        data = self.rfile.read(length)
        value = json.loads(data or b"{}")
        if not isinstance(value, dict):
            raise ValueError("Expected a JSON object.")
        return value

    def do_GET(self) -> None:  # noqa: N802
        request = urlparse(self.path)
        if request.path == "/api/saved-channels":
            self.send_json({"channels": list_saved_channels()})
            return
        if request.path.startswith("/api/saved-channels/"):
            suffix = request.path.removeprefix("/api/saved-channels/")
            if suffix.endswith("/downloads"):
                folder_name = unquote(suffix.removesuffix("/downloads").rstrip("/"))
                try:
                    self.send_json({"downloads": downloaded_captions(folder_name)})
                except ValueError as exc:
                    self.send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
                return
            try:
                self.send_json(saved_channel_summary(unquote(suffix)))
            except ValueError as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
            return
        if request.path.startswith("/api/caption-files/"):
            self.serve_caption_file(request.path)
            return
        if request.path == "/api/channel":
            values = parse_qs(request.query)
            try:
                self.send_json(channel_summary(values.get("channel_url", [""])[0]))
            except ValueError as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if request.path == "/api/runs/latest":
            with RUNS_LOCK:
                run = next(reversed(RUNS.values()), None)
            if not run:
                self.send_json({"error": "No runs have started yet."}, HTTPStatus.NOT_FOUND)
            else:
                self.send_json(run.snapshot())
            return
        if request.path.startswith("/api/runs/"):
            run_id = request.path.rsplit("/", 1)[-1]
            with RUNS_LOCK:
                run = RUNS.get(run_id)
            if not run:
                self.send_json({"error": "Run not found."}, HTTPStatus.NOT_FOUND)
            else:
                self.send_json(run.snapshot())
            return
        self.serve_static(request.path)

    def serve_caption_file(self, request_path: str) -> None:
        parts = [unquote(part) for part in request_path.split("/") if part]
        if len(parts) != 6 or parts[:2] != ["api", "caption-files"]:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        _api, _captions, folder_name, video_id, track_type, filename = parts
        if track_type not in {"manual", "auto"} or Path(filename).name != filename or not filename.endswith(".vtt"):
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        try:
            channel_dir = saved_manifest(folder_name).parent.resolve()
        except ValueError:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        caption = (channel_dir / "captions" / video_id / track_type / filename).resolve()
        if channel_dir not in caption.parents or not caption.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        content = caption.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/vtt; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/api/runs":
            self.send_json({"error": "Not found."}, HTTPStatus.NOT_FOUND)
            return
        try:
            run = start_run(self.read_json())
        except RuntimeError as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.CONFLICT)
        except (ValueError, json.JSONDecodeError) as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        else:
            self.send_json(run.snapshot(), HTTPStatus.CREATED)

    def serve_static(self, request_path: str) -> None:
        relative = "index.html" if request_path in {"", "/"} else request_path.lstrip("/")
        target = (STATIC_ROOT / relative).resolve()
        if STATIC_ROOT not in target.parents and target != STATIC_ROOT:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        if not target.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        content_type = "text/html; charset=utf-8" if target.suffix == ".html" else "text/plain; charset=utf-8"
        content = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)


def main() -> None:
    host, port = "127.0.0.1", 8765
    server = ThreadingHTTPServer((host, port), AppHandler)
    print(f"Caption Queue is running at http://{host}:{port}")
    print("Press Ctrl-C to stop the server.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nServer stopped.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
