# YouTube Channel Caption Fetcher

A local, resumable command-line tool that uses [`yt-dlp`](https://github.com/yt-dlp/yt-dlp) to:

1. find public videos from a YouTube channel's **Videos**, **Shorts**, and **Live** tabs;
2. store the work queue in a plain CSV file;
3. download available manual and auto-generated captions in small batches.

It does not download video or audio files, and it does not need a YouTube Data API key.

## Setup

Requires Python 3.10 or newer.

```bash
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements.txt
```

## Run it

Use the same canonical channel URL for subsequent commands.

```bash
# First run: enumerate all currently available public videos.
python3 yt_captions.py discover https://www.youtube.com/@example

# See the local queue.
python3 yt_captions.py status https://www.youtube.com/@example

# Download only one video's English captions (the conservative default).
python3 yt_captions.py download https://www.youtube.com/@example

# Process up to three videos, with two simultaneous yt-dlp workers.
python3 yt_captions.py download https://www.youtube.com/@example --limit 3 --workers 2

# Later: inspect only recent entries and append newly seen video IDs to the queue.
python3 yt_captions.py sync https://www.youtube.com/@example
```

`sync` inspects the newest 50 entries from each channel tab by default. Increase the safety window when a channel may make older videos public later:

```bash
python3 yt_captions.py sync https://www.youtube.com/@example --sync-lookback 150
```

## Captions and retrying

The default is to request English captions. This avoids the large number of subtitle requests that `all` can create. Select a comma-separated language list when needed:

```bash
python3 yt_captions.py download https://www.youtube.com/@example --limit 2 --languages en,zh-Hans --request-delay 2
```

Manual and auto-generated tracks are written separately so neither overwrites the other:

```text
data/
  example-1234abcd/
    videos.csv
    captions/
      VIDEO_ID/
        manual/VIDEO_ID.en.vtt
        auto/VIDEO_ID.en.vtt
```

The CSV uses these statuses:

- `pending`: discovered but not yet attempted;
- `processing`: claimed by the active run (reset to `pending` after an interruption);
- `complete`: one or more subtitle files were saved;
- `no_captions`: the video was reached but no selected track was available;
- `failed`: a temporary site, network, or extraction error occurred.

Retry only failed jobs:

```bash
python3 yt_captions.py download https://www.youtube.com/@example --limit 3 --retry-failed
```

To intentionally fetch a completed or captionless video again, add `--force`.

## Local UI

Start the local interface:

```bash
python3 app.py
```

Then open [http://127.0.0.1:8765](http://127.0.0.1:8765). The UI lets you enter a channel address, run discovery, sync recent videos, and download a deliberately small batch. It shows the live combined command log, the CSV manifest path, the captions directory, and the current queue counts.

Use **下载全部待处理字幕** to enqueue every pending video in the selected channel in one click. It uses the currently selected worker count and request interval, so it can run for a long time on a large channel; the regular batch button remains available when you want tighter control.

On startup, the UI scans `data/*/videos.csv` and automatically selects the most recently updated saved channel. Choose another channel from **已保存频道** to restore its queue and local paths; its downloaded VTT files are listed below the controls and can be opened directly in the browser. New discoveries record their canonical channel URL in a one-row `channel.csv` next to the manifest. Existing folders without that file are supported by inferring a handle from the folder name.

The interface binds to `127.0.0.1` only, so it is accessible only from this Mac. It permits one task at a time to prevent concurrent writes to the CSV manifest.

Each UI run also persists its combined log under `data/runs/<run-id>.log`. Start with one worker, a single video, and a two-second request interval. If YouTube returns HTTP 429, wait before using the UI's **retry failed tasks** option; raising concurrency or using `all` languages makes rate limiting more likely.

## Notes

- Keep the worker count low (start with 1–3) and run small batches. YouTube may rate-limit automated requests.
- Public availability does not guarantee that captions exist. Private, deleted, member-only, age-restricted, or region-restricted content may be inaccessible.
- Use this only for content you own or are authorized to process, and comply with YouTube's terms and the relevant copyright rules.

## Cloud deployment (Phase 1)

The repository now also includes a cloud-first implementation: React/Vite on Netlify, Supabase for authenticated data and private VTT storage, and GitHub Actions as a bounded Python/yt-dlp worker. The local CSV app remains available and is not replaced by this migration.

Follow [the cloud deployment guide](docs/cloud-deployment.md) to create the Supabase project, add the required GitHub and Netlify secrets, and deploy. The frontend is built with:

```bash
npm install
npm run build
```

The cloud Worker uses one GitHub Actions concurrency group and small jobs by default. It is suitable for the initial personal/internal service, while a persistent container Worker is the intended next step once throughput or reliability requirements grow.
