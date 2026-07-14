#!/usr/bin/env python3
"""Incrementally collect public YouTube captions with yt-dlp.

This tool deliberately uses a CSV manifest rather than a database.  It first
discovers public videos from a channel's videos, shorts, and streams tabs, then
downloads captions in small, resumable batches.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import hashlib
import os
import re
import sys
import tempfile
import threading
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit, urlunsplit


FIELDNAMES = [
    "video_id",
    "url",
    "title",
    "published_at",
    "source_tab",
    "status",
    "caption_type",
    "language",
    "caption_path",
    "attempts",
    "last_attempt_at",
    "error",
]
CHANNEL_FIELDNAMES = ["channel_url", "recorded_at"]

TAB_NAMES = ("videos", "shorts", "streams")
PENDING = "pending"
PROCESSING = "processing"
COMPLETE = "complete"
NO_CAPTIONS = "no_captions"
FAILED = "failed"


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def require_ytdlp() -> Any:
    try:
        import yt_dlp
    except ImportError as exc:
        raise SystemExit(
            "yt-dlp is not installed. Run: python3 -m pip install -r requirements.txt"
        ) from exc
    return yt_dlp


def normalize_channel_url(channel_url: str) -> str:
    """Make equivalent channel URLs use the same local directory."""
    value = channel_url.strip()
    if not value:
        raise ValueError("A YouTube channel URL is required.")
    if not value.startswith(("http://", "https://")):
        value = f"https://www.youtube.com/{value.lstrip('/')}"

    parsed = urlsplit(value)
    if "youtube.com" not in parsed.netloc.lower():
        raise ValueError("Expected a youtube.com channel URL.")
    path = parsed.path.rstrip("/")
    for tab in TAB_NAMES:
        if path.endswith(f"/{tab}"):
            path = path[: -(len(tab) + 1)]
            break
    # Handles are case-insensitive; lower-casing them prevents accidental
    # duplicate local manifests. Channel IDs keep their original case.
    if path.startswith("/@"):
        path = path.lower()
    return urlunsplit(("https", parsed.netloc.lower(), path, "", ""))


def channel_directory(channel_url: str, output_root: Path) -> Path:
    canonical = normalize_channel_url(channel_url)
    label = canonical.rsplit("/", 1)[-1].lstrip("@") or "channel"
    label = re.sub(r"[^A-Za-z0-9._-]+", "-", label).strip("-.") or "channel"
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:8]
    return output_root / f"{label}-{digest}"


def tab_urls(channel_url: str) -> dict[str, str]:
    canonical = normalize_channel_url(channel_url)
    return {tab: f"{canonical}/{tab}" for tab in TAB_NAMES}


def empty_row(video_id: str, url: str, title: str, published_at: str, source_tab: str) -> dict[str, str]:
    return {
        "video_id": video_id,
        "url": url,
        "title": title,
        "published_at": published_at,
        "source_tab": source_tab,
        "status": PENDING,
        "caption_type": "",
        "language": "",
        "caption_path": "",
        "attempts": "0",
        "last_attempt_at": "",
        "error": "",
    }


def load_manifest(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames != FIELDNAMES:
            raise ValueError(f"Unexpected columns in {path}. Expected: {', '.join(FIELDNAMES)}")
        return [{name: row.get(name, "") for name in FIELDNAMES} for row in reader]


def write_manifest(path: Path, rows: Iterable[dict[str, str]]) -> None:
    """Atomically replace the manifest so Ctrl-C cannot corrupt it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", newline="", dir=path.parent, delete=False, prefix=f".{path.name}."
    ) as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDNAMES)
        writer.writeheader()
        writer.writerows({name: row.get(name, "") for name in FIELDNAMES} for row in rows)
        temporary_path = Path(handle.name)
    os.replace(temporary_path, path)


def to_published_at(info: dict[str, Any]) -> str:
    timestamp = info.get("timestamp") or info.get("release_timestamp")
    if timestamp:
        return datetime.fromtimestamp(timestamp, timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    upload_date = str(info.get("upload_date") or "")
    if re.fullmatch(r"\d{8}", upload_date):
        return f"{upload_date[:4]}-{upload_date[4:6]}-{upload_date[6:]}T00:00:00Z"
    return ""


def discover_entries(channel_url: str, lookback: int | None = None, verbose: bool = False) -> list[dict[str, str]]:
    """Return de-duplicated public video records from the three channel tabs."""
    yt_dlp = require_ytdlp()
    found: dict[str, dict[str, str]] = {}
    for tab, tab_url in tab_urls(channel_url).items():
        options: dict[str, Any] = {
            "extract_flat": True,
            "skip_download": True,
            "quiet": not verbose,
            "no_warnings": not verbose,
            "ignoreerrors": True,
        }
        if lookback is not None:
            options["playlistend"] = lookback
        try:
            print(f"Reading {tab}: {tab_url}")
            with yt_dlp.YoutubeDL(options) as downloader:
                result = downloader.extract_info(tab_url, download=False) or {}
        except Exception as exc:  # yt-dlp reports site/network failures through many exception types.
            print(f"Warning: could not read {tab}: {exc}", file=sys.stderr)
            continue

        for entry in result.get("entries") or []:
            if not entry:
                continue
            video_id = str(entry.get("id") or "")
            if not video_id:
                continue
            found.setdefault(
                video_id,
                empty_row(
                    video_id=video_id,
                    url=f"https://www.youtube.com/watch?v={video_id}",
                    title=str(entry.get("title") or video_id),
                    published_at=to_published_at(entry),
                    source_tab=tab,
                ),
            )
    return sorted(found.values(), key=lambda row: (row["published_at"], row["video_id"]), reverse=True)


def merge_discoveries(existing: list[dict[str, str]], discovered: list[dict[str, str]]) -> tuple[list[dict[str, str]], int]:
    known = {row["video_id"] for row in existing}
    additions = [row for row in discovered if row["video_id"] not in known]
    rows = existing + additions
    rows.sort(key=lambda row: (row["published_at"], row["video_id"]), reverse=True)
    return rows, len(additions)


def manifest_path(channel_url: str, output_root: Path) -> Path:
    return channel_directory(channel_url, output_root) / "videos.csv"


def channel_metadata_path(channel_url: str, output_root: Path) -> Path:
    return channel_directory(channel_url, output_root) / "channel.csv"


def write_channel_metadata(channel_url: str, output_root: Path) -> None:
    """Record the canonical channel address beside its manifest for the local UI."""
    canonical = normalize_channel_url(channel_url)
    path = channel_metadata_path(canonical, output_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", newline="", dir=path.parent, delete=False, prefix=f".{path.name}."
    ) as handle:
        writer = csv.DictWriter(handle, fieldnames=CHANNEL_FIELDNAMES)
        writer.writeheader()
        writer.writerow({"channel_url": canonical, "recorded_at": utc_now()})
        temporary_path = Path(handle.name)
    os.replace(temporary_path, path)


def run_discovery(args: argparse.Namespace, incremental: bool) -> int:
    path = manifest_path(args.channel_url, args.output_root)
    existing = load_manifest(path)
    lookback = args.sync_lookback if incremental else None
    discovered = discover_entries(args.channel_url, lookback=lookback, verbose=args.verbose)
    rows, additions = merge_discoveries(existing, discovered)
    write_manifest(path, rows)
    write_channel_metadata(args.channel_url, args.output_root)
    scope = f"latest {args.sync_lookback} entries per tab" if incremental else "all available entries"
    print(f"Scanned {scope}; found {len(discovered)} unique videos, added {additions} new rows.")
    print(f"Manifest: {path}")
    return 0


@dataclass(frozen=True)
class DownloadResult:
    video_id: str
    status: str
    caption_type: str = ""
    language: str = ""
    caption_path: str = ""
    error: str = ""


class RequestThrottle:
    """Share one conservative request interval among all subtitle workers."""

    def __init__(self, delay_seconds: float) -> None:
        self.delay_seconds = delay_seconds
        self._next_request_at = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        if self.delay_seconds <= 0:
            return
        with self._lock:
            now = time.monotonic()
            wait_seconds = max(0.0, self._next_request_at - now)
            self._next_request_at = max(now, self._next_request_at) + self.delay_seconds
        if wait_seconds:
            time.sleep(wait_seconds)


def language_values(paths: list[Path], video_id: str) -> str:
    languages: set[str] = set()
    for path in paths:
        # yt-dlp normally names files as <video_id>.<language>.vtt.
        parts = path.name.split(".")
        if len(parts) >= 3 and parts[0] == video_id:
            languages.add(parts[-2])
    return ",".join(sorted(languages))


def download_subtitles(
    row: dict[str, str],
    caption_root: Path,
    languages: list[str],
    verbose: bool = False,
    throttle: RequestThrottle | None = None,
) -> DownloadResult:
    """Download manual and auto tracks into separate directories for one video."""
    yt_dlp = require_ytdlp()
    video_dir = caption_root / row["video_id"]
    manual_dir = video_dir / "manual"
    automatic_dir = video_dir / "auto"
    manual_dir.mkdir(parents=True, exist_ok=True)
    automatic_dir.mkdir(parents=True, exist_ok=True)

    common: dict[str, Any] = {
        "skip_download": True,
        "noplaylist": True,
        "quiet": not verbose,
        "no_warnings": not verbose,
        "subtitleslangs": languages,
        "subtitlesformat": "vtt/best",
    }
    problems: list[str] = []
    for track_type, directory, options in (
        ("manual", manual_dir, {"writesubtitles": True, "writeautomaticsub": False}),
        ("auto", automatic_dir, {"writesubtitles": False, "writeautomaticsub": True}),
    ):
        try:
            if throttle:
                throttle.wait()
            print(f"Checking {track_type} subtitles for {row['video_id']}")
            invocation = common | options | {"outtmpl": {"subtitle": str(directory / "%(id)s.%(ext)s")}}
            with yt_dlp.YoutubeDL(invocation) as downloader:
                # skip_download prevents video/audio media downloads; download=True
                # is still required for yt-dlp to write the selected subtitle files.
                downloader.extract_info(row["url"], download=True)
        except Exception as exc:
            problems.append(f"{track_type}: {exc}")

    manual_paths = sorted(manual_dir.glob("*.vtt"))
    auto_paths = sorted(automatic_dir.glob("*.vtt"))
    paths = manual_paths + auto_paths
    if paths:
        types = ",".join(kind for kind, values in (("manual", manual_paths), ("auto", auto_paths)) if values)
        relative_directory = str(video_dir.relative_to(caption_root.parent))
        return DownloadResult(
            video_id=row["video_id"],
            status=COMPLETE,
            caption_type=types,
            language=language_values(paths, row["video_id"]),
            caption_path=relative_directory,
            error="; ".join(problems),
        )
    if problems:
        return DownloadResult(video_id=row["video_id"], status=FAILED, error="; ".join(problems))
    return DownloadResult(video_id=row["video_id"], status=NO_CAPTIONS)


def selected_rows(rows: list[dict[str, str]], limit: int, retry_failed: bool, force: bool) -> list[dict[str, str]]:
    allowed = {PENDING}
    if retry_failed:
        allowed.add(FAILED)
    if force:
        allowed |= {COMPLETE, NO_CAPTIONS}
    return [row for row in rows if row["status"] in allowed][:limit]


def run_download(args: argparse.Namespace) -> int:
    path = manifest_path(args.channel_url, args.output_root)
    if not path.exists():
        raise SystemExit(f"No manifest at {path}. Run discover first.")
    rows = load_manifest(path)
    # A previous interruption may have left claimed work behind. It is safe to try it again.
    for row in rows:
        if row["status"] == PROCESSING:
            row["status"] = PENDING
            row["error"] = "Recovered after an interrupted run."

    jobs = selected_rows(rows, args.limit, args.retry_failed, args.force)
    if not jobs:
        print("No matching videos to download.")
        return 0

    for row in jobs:
        row["status"] = PROCESSING
        row["attempts"] = str(int(row["attempts"] or 0) + 1)
        row["last_attempt_at"] = utc_now()
        row["error"] = ""
        print(f"Queued {row['video_id']} {row['title']}")
    write_manifest(path, rows)

    languages = [item.strip() for item in args.languages.split(",") if item.strip()]
    if not languages:
        raise SystemExit("--languages must contain at least one language or 'all'.")
    caption_root = path.parent / "captions"
    throttle = RequestThrottle(args.request_delay)
    print(f"Processing {len(jobs)} video(s) with {args.workers} worker(s).")
    print(f"Global subtitle request interval: {args.request_delay:g}s.")

    by_id = {row["video_id"]: row for row in rows}
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = {
            executor.submit(download_subtitles, row, caption_root, languages, args.verbose, throttle): row["video_id"]
            for row in jobs
        }
        for future in concurrent.futures.as_completed(futures):
            video_id = futures[future]
            try:
                result = future.result()
            except Exception as exc:  # Defensive: a worker should normally convert this to DownloadResult.
                result = DownloadResult(video_id=video_id, status=FAILED, error=str(exc))
            row = by_id[result.video_id]
            row["status"] = result.status
            row["caption_type"] = result.caption_type
            row["language"] = result.language
            row["caption_path"] = result.caption_path
            row["error"] = result.error
            write_manifest(path, rows)
            print(f"{result.status:11} {result.video_id} {row['title']}")
    return 0


def run_status(args: argparse.Namespace) -> int:
    path = manifest_path(args.channel_url, args.output_root)
    rows = load_manifest(path)
    counts = Counter(row["status"] for row in rows)
    print(f"Manifest: {path}")
    print(f"Total: {len(rows)}")
    for status in (PENDING, PROCESSING, COMPLETE, NO_CAPTIONS, FAILED):
        print(f"{status:11} {counts[status]}")
    return 0


def add_shared_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("channel_url", help="YouTube channel URL, handle, or /channel/UC… path")
    parser.add_argument("--output-root", type=Path, default=Path("data"), help="Directory containing per-channel CSV manifests (default: data)")
    parser.add_argument("--verbose", action="store_true", help="Show yt-dlp extraction messages in the terminal.")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Discover and download YouTube captions using yt-dlp and a CSV manifest.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    discover = subparsers.add_parser("discover", help="Scan all available public videos and add unknown ones to videos.csv.")
    add_shared_arguments(discover)
    discover.set_defaults(handler=lambda args: run_discovery(args, incremental=False))

    sync = subparsers.add_parser("sync", help="Scan only the latest entries from each channel tab and add unknown videos.")
    add_shared_arguments(sync)
    sync.add_argument("--sync-lookback", type=int, default=50, help="Newest entries to inspect per tab (default: 50)")
    sync.set_defaults(handler=lambda args: run_discovery(args, incremental=True))

    download = subparsers.add_parser("download", help="Download captions for a small batch of queued videos.")
    add_shared_arguments(download)
    download.add_argument("--limit", type=int, default=1, help="Maximum videos to process this run (default: 1)")
    download.add_argument("--workers", type=int, default=1, help="Concurrent yt-dlp workers (default: 1)")
    download.add_argument("--languages", default="en", help="Comma-separated caption languages, or 'all' (default: en)")
    download.add_argument(
        "--request-delay",
        type=float,
        default=2.0,
        help="Minimum seconds between subtitle requests across all workers (default: 2)",
    )
    download.add_argument("--retry-failed", action="store_true", help="Include previously failed videos.")
    download.add_argument("--force", action="store_true", help="Also re-download completed or captionless videos.")
    download.set_defaults(handler=run_download)

    status = subparsers.add_parser("status", help="Show task counts in the CSV manifest.")
    add_shared_arguments(status)
    status.set_defaults(handler=run_status)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if getattr(args, "limit", 1) < 1:
        raise SystemExit("--limit must be at least 1.")
    if getattr(args, "workers", 1) < 1:
        raise SystemExit("--workers must be at least 1.")
    if getattr(args, "sync_lookback", 1) < 1:
        raise SystemExit("--sync-lookback must be at least 1.")
    if getattr(args, "request_delay", 0.0) < 0:
        raise SystemExit("--request-delay cannot be negative.")
    try:
        return args.handler(args)
    except ValueError as exc:
        raise SystemExit(f"Error: {exc}") from exc


if __name__ == "__main__":
    raise SystemExit(main())
