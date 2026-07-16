#!/usr/bin/env python3
"""GitHub Actions worker for the cloud Caption Queue.

The worker is intentionally stateless: Supabase owns the queue and the VTT
files, while the runner only uses a temporary directory for yt-dlp output.
Keep SUPABASE_SERVICE_ROLE_KEY in GitHub Actions Secrets, never in the browser.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import yt_captions


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class SupabaseApi:
    """Small dependency-free REST client for the trusted service-role worker."""

    def __init__(self, url: str, service_role_key: str) -> None:
        if not url or not service_role_key:
            raise ValueError("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are required.")
        self.url = url.rstrip("/")
        self.headers = {
            "apikey": service_role_key,
            "Authorization": f"Bearer {service_role_key}",
            "Content-Type": "application/json",
        }

    def request(
        self,
        method: str,
        path: str,
        payload: Any | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        profile_headers = {"Accept-Profile": "youtube_caption"} if method in {"GET", "HEAD"} else {"Content-Profile": "youtube_caption"}
        request_headers = self.headers | profile_headers | (headers or {})
        request = Request(f"{self.url}{path}", data=body, headers=request_headers, method=method)
        try:
            with urlopen(request, timeout=60) as response:
                raw = response.read()
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Supabase API {method} {path} failed ({exc.code}): {detail}") from exc
        return json.loads(raw) if raw else None

    def list(self, table: str, query: dict[str, str]) -> list[dict[str, Any]]:
        return self.request("GET", f"/rest/v1/{table}?{urlencode(query)}")

    def one(self, table: str, record_id: str) -> dict[str, Any] | None:
        rows = self.list(table, {"select": "*", "id": f"eq.{record_id}", "limit": "1"})
        return rows[0] if rows else None

    def insert(self, table: str, payload: dict[str, Any] | list[dict[str, Any]], *, upsert: str | None = None) -> Any:
        query = f"?on_conflict={upsert}" if upsert else ""
        preference = "return=representation" if not upsert else "resolution=merge-duplicates,return=representation"
        return self.request("POST", f"/rest/v1/{table}{query}", payload, {"Prefer": preference})

    def update(self, table: str, record_id: str, payload: dict[str, Any]) -> Any:
        return self.request("PATCH", f"/rest/v1/{table}?id=eq.{record_id}", payload, {"Prefer": "return=representation"})

    def rpc(self, name: str, payload: dict[str, Any]) -> Any:
        return self.request("POST", f"/rest/v1/rpc/{name}", payload)

    def upload_vtt(self, path: str, content: bytes) -> None:
        request = Request(
            f"{self.url}/storage/v1/object/youtube-caption/{path}",
            data=content,
            method="POST",
            headers={
                "apikey": self.headers["apikey"],
                "Authorization": self.headers["Authorization"],
                "Content-Type": "text/vtt; charset=utf-8",
                "x-upsert": "true",
            },
        )
        try:
            with urlopen(request, timeout=60):
                return
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Supabase Storage upload failed ({exc.code}): {detail}") from exc


class CaptionWorker:
    def __init__(self, api: SupabaseApi) -> None:
        self.api = api

    def log(self, job_id: str, message: str, level: str = "info") -> None:
        print(f"[{level}] {message}", flush=True)
        self.api.insert("job_logs", {"job_id": job_id, "level": level, "message": message})

    def next_queued_job(self) -> dict[str, Any] | None:
        rows = self.api.list("jobs", {"select": "*", "status": "eq.queued", "order": "created_at.asc", "limit": "1"})
        return rows[0] if rows else None

    def run(self, job_id: str | None) -> int:
        job = self.api.one("jobs", job_id) if job_id else self.next_queued_job()
        if not job:
            print("No queued jobs.")
            return 0
        if job["status"] not in {"queued", "running"}:
            print(f"Job {job['id']} is already {job['status']}; skipping.")
            return 0

        self.api.update("jobs", job["id"], {"status": "running", "started_at": utc_now(), "error_summary": None})
        try:
            channel = self.api.one("channels", job["channel_id"])
            if not channel:
                raise RuntimeError("Channel no longer exists.")
            self.log(job["id"], f"Started {job['kind']} for {channel['youtube_url']}.")
            if job["kind"] in {"discover", "sync"}:
                self.discover(job, channel)
            elif job["kind"] == "download":
                self.download(job, channel)
            else:
                raise RuntimeError(f"Unsupported job type: {job['kind']}")
        except Exception as exc:
            self.api.update("jobs", job["id"], {"status": "failed", "finished_at": utc_now(), "error_summary": str(exc)[:2_000]})
            self.log(job["id"], str(exc), "error")
            return 1
        self.api.update("jobs", job["id"], {"status": "complete", "finished_at": utc_now()})
        self.log(job["id"], "Job complete.")
        return 0

    def discover(self, job: dict[str, Any], channel: dict[str, Any]) -> None:
        settings = job.get("settings") or {}
        lookback = int(settings.get("sync_lookback", 50)) if job["kind"] == "sync" else None
        entries = yt_captions.discover_entries(channel["youtube_url"], lookback=lookback, verbose=True)
        records = [
            {
                "channel_id": channel["id"],
                "youtube_video_id": entry["video_id"],
                "youtube_url": entry["url"],
                "title": entry["title"],
                "published_at": entry["published_at"] or None,
                "source_tab": entry["source_tab"],
            }
            for entry in entries
        ]
        if records:
            self.api.insert("videos", records, upsert="channel_id,youtube_video_id")
        self.api.update("channels", channel["id"], {"last_synced_at": utc_now()})
        self.log(job["id"], f"Found {len(records)} public videos.")

    def download(self, job: dict[str, Any], channel: dict[str, Any]) -> None:
        settings = job.get("settings") or {}
        claimed = self.api.rpc("claim_job_items", {"p_job_id": job["id"], "p_limit": 100}) or []
        if not claimed:
            self.log(job["id"], "No pending videos in this download job.")
            return

        languages = [part.strip() for part in str(settings.get("languages", "en")).split(",") if part.strip()]
        if not languages:
            raise ValueError("Caption languages cannot be empty.")
        delay = float(settings.get("request_delay", 2))
        throttle = yt_captions.RequestThrottle(delay)
        completed = failed = 0
        with tempfile.TemporaryDirectory(prefix="caption-queue-") as temporary:
            root = Path(temporary)
            for item in claimed:
                try:
                    self.download_one(job, channel, item, root, languages, throttle)
                    completed += 1
                except Exception as exc:
                    failed += 1
                    self.finish_item(item, "failed", str(exc))
                    self.api.update("videos", item["video_id"], {
                        "caption_status": "failed",
                        "caption_attempts": self.video_attempts(item["video_id"]),
                        "last_captioned_at": utc_now(),
                        "last_error": str(exc)[:2_000],
                    })
                    self.log(job["id"], f"{item['youtube_video_id']}: {exc}", "error")
        self.log(job["id"], f"Processed {len(claimed)} videos: {completed} saved, {failed} failed.")

    def video_attempts(self, video_id: str) -> int:
        video = self.api.one("videos", video_id)
        return int(video.get("caption_attempts", 0)) + 1 if video else 1

    def finish_item(self, item: dict[str, Any], status: str, error: str | None = None) -> None:
        self.api.update("job_items", item["job_item_id"], {"status": status, "error": error, "finished_at": utc_now()})

    def download_one(
        self,
        job: dict[str, Any],
        channel: dict[str, Any],
        item: dict[str, Any],
        root: Path,
        languages: list[str],
        throttle: yt_captions.RequestThrottle,
    ) -> None:
        self.log(job["id"], f"Checking captions for {item['youtube_video_id']}.")
        self.api.update("videos", item["video_id"], {"caption_status": "processing"})
        result = yt_captions.download_subtitles(
            {
                "video_id": item["youtube_video_id"],
                "url": item["youtube_url"],
                "title": item["title"],
            },
            root / "captions",
            languages,
            verbose=True,
            throttle=throttle,
        )
        if result.status == yt_captions.FAILED:
            raise RuntimeError(result.error or "yt-dlp could not download captions")

        if result.status == yt_captions.COMPLETE:
            self.upload_tracks(job, channel, item, root)
        self.finish_item(item, result.status, result.error or None)
        self.api.update("videos", item["video_id"], {
            "caption_status": result.status,
            "caption_attempts": self.video_attempts(item["video_id"]),
            "last_captioned_at": utc_now(),
            "last_error": result.error or None,
        })

    def upload_tracks(self, job: dict[str, Any], channel: dict[str, Any], item: dict[str, Any], root: Path) -> None:
        video_dir = root / "captions" / item["youtube_video_id"]
        uploaded = 0
        for source in ("manual", "auto"):
            for local_file in (video_dir / source).glob("*.vtt"):
                language = local_file.name.removeprefix(f"{item['youtube_video_id']}.").removesuffix(".vtt")
                storage_path = "/".join((job["user_id"], channel["id"], item["video_id"], source, local_file.name))
                self.api.upload_vtt(storage_path, local_file.read_bytes())
                self.api.insert("caption_tracks", {
                    "video_id": item["video_id"],
                    "source": source,
                    "language": language,
                    "storage_path": storage_path,
                }, upsert="video_id,source,language")
                uploaded += 1
        if not uploaded:
            raise RuntimeError("yt-dlp reported captions, but no VTT files were produced")
        self.log(job["id"], f"Saved {uploaded} VTT track(s) for {item['youtube_video_id']}.")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run a queued cloud caption job.")
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--job-id", help="Specific Supabase job UUID")
    selection.add_argument("--next-job", action="store_true", help="Claim the oldest queued job")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    api = SupabaseApi(os.environ.get("SUPABASE_URL", ""), os.environ.get("SUPABASE_SERVICE_ROLE_KEY", ""))
    return CaptionWorker(api).run(args.job_id)


if __name__ == "__main__":
    sys.exit(main())
