# dredge

A queue-and-archive **download orchestrator** for Windows. Paste links; Dredge
decides what to fetch, with which engine, and into which folder, then records
what was downloaded so nothing is fetched twice.

It does not download by itself. The work is done by command-line engines:
[yt-dlp](https://github.com/yt-dlp/yt-dlp),
[gallery-dl](https://github.com/mikf/gallery-dl), and optionally megatools,
mediafire_rs, gdown, ffmpeg and Node.js.

> **Amateur, vibe-coded project.** Written for one personal archive, largely
> with AI help and tested against real downloads. No support or roadmap; read a
> diff before trusting it with a large library. For a polished downloader, use
> the engines directly.

## What it looks like

### Main window

![Dredge console with four lanes busy and the lane board underneath](docs/images/lanes.png)

Dredge runs in a console window. The **lane board** at the bottom has one line
per download slot: queue position, the URL or file being written, percentage and
speed. Finished links scroll above it with their engine (`OK|gallery-dl`,
`OK|yt-dlp`, `FAILED`, `OFFLINE`, ...) and a clickable output path. **M** opens
the menu; **P** pauses or resumes.

### Web panel (optional)

![Dredge web panel on the Lanes tab: four lanes with engine, folder, progress, speed and file, plus the last run log](docs/images/panel.png)

A local web panel that runs next to Dredge and never takes its lock. It shows
live lanes with engine, folder, progress, speed and current file, the last run
log, and tabs for the queue, clipboard, failed, skipped, offline and archive
history. It exposes the same controls as the console menu: pause/resume,
start/close, retry, skip, delete, queue copied links, and run options such as
records check and when-done action.

```powershell
.venv\Scripts\pip install "dredge[ui]"
dredge-panel --root D:\path\to\runtime    # http://127.0.0.1:8765
```

From a release zip, `start-panel.cmd` (or `./start-panel.sh`) installs the UI
extra on first run and starts the panel for you.

## Why another downloader?

The engines are excellent at downloading and poor at bookkeeping. Dredge adds
the boring parts around them:

- **Queue** (`data/queue.txt`) that waits for links and survives restarts.
- **Archive** (`data/downloads.tsv`) of every URL and the files it produced.
- **Separate records** for failures, dead posts and parked links.
- **Site knowledge in text config** (`config/sites.txt`), never hardcoded.
- **Unattended operation**: clipboard watching, automatic passes, pause/resume,
  a console lane board and an optional local web panel.

## What it improves in engine usage

- **Fallback chain** - tries engine tiers in order and advances only when one
  fails or produces nothing.
- **Fast creator expansion** - lists creator/profile pages into per-item URLs
  first instead of crawling and downloading every post in one run.
- **Duplicate checks** - records check (on by default, saved in `dredge.conf`
  so it persists across restarts) filters clipboard links against
  queue/fail/offline/later and the archive when queueing; the Queue tab also has
  a background remove-duplicates action. Pass planning does not drop duplicate
  queue lines.
- **Engine-native options** - cookies, filters, naming, retries and templates
  are passed through engine flags and config; Dredge does not reimplement them.
- **Outcome classification** - reads engine output to tell success from pending,
  offline/deleted, private/locked, failed and quota/rate-limit states.
- **Host policy** - serializes or caps hosts that dislike parallel requests,
  with spaced retries for transient errors.
- **Safe verification** - trusts engine manifests for what was actually written
  and resumes partial downloads without overwriting existing files.
- **Workaround tracking** - site-specific engine gaps are recorded in
  `src/dredge/workarounds.json` and audited so they can be removed when upstream
  fixes them.

## Install

Needs Python 3.11+ and the engines you actually use.

```powershell
winget install yt-dlp.yt-dlp
winget install mikf.gallery-dl
winget install Gyan.FFmpeg
winget install OpenJS.NodeJS
```

### Release zip (download, extract, run)

Download the latest `dredge-*.zip` from the
[Releases](https://github.com/thgdorns/dredge-downloader/releases) page, extract
it, and run `start-dredge.cmd` (Windows) or `./start-dredge.sh`. The first run
creates a local `.venv`, installs the Python dependencies, copies the example
configs into `config/`, and starts Dredge.

### From source

```powershell
git clone https://github.com/thgdorns/dredge-downloader.git
cd dredge-downloader
py -3.11 -m venv .venv
.venv\Scripts\pip install -e ".[dev]"
```

## Quick start

```powershell
copy config\sites.example.txt        config\sites.txt
copy config\mirrors.example.txt      config\mirrors.txt
copy config\filehosts.example.txt    config\filehosts.txt
copy config\generic-sites.example.txt config\generic-sites.txt
copy config\ytdlp.conf.example       config\ytdlp.conf
copy config\ytdlp-generic.conf.example config\ytdlp-generic.conf
copy config\gallery-dl.conf.example  config\gallery-dl.conf

# put one URL per line into data\queue.txt, then:
.venv\Scripts\dredge --once --dry-run   # what would happen
.venv\Scripts\dredge                    # stay running, wait for links
```

Point at the folder holding `config/`, `data/` and `logs/` with `--root DIR`
(default: current directory). **M** opens the menu; **P** pauses/resumes.

## Configuration and docs

- [`config/sites.example.txt`](config/sites.example.txt) - per-host rules and
  every config key.
- [`config/dredge.conf.example`](config/dredge.conf.example) - destinations,
  fallback drives, tool paths and limits.
- [`docs/site-notes.md`](docs/site-notes.md) - why each site rule exists.
- [`docs/engine-watch.md`](docs/engine-watch.md) - auditing engine workarounds.
- [`docs/credits.md`](docs/credits.md) - the projects and people Dredge builds on.

```bash
py -3.13 -m pytest
```

## Privacy

The repository contains **code and example configs only**. Real config files,
cookies, `data/` and `logs/` are gitignored. Never paste a cookie into an issue.

## Credits

Dredge is a thin layer over other people's excellent work:

- **[NiceGUI](https://nicegui.io/)** by zauberzeug - the optional local web
  panel is built with it. Thank you!
- **[Rich](https://github.com/Textualize/rich)**, **[prompt-toolkit](https://github.com/prompt-toolkit/python-prompt-toolkit)** and **[pyperclip](https://github.com/asweigart/pyperclip)** - console rendering, interactions and clipboard support.
- **Download engines** - [yt-dlp](https://github.com/yt-dlp/yt-dlp), [gallery-dl](https://github.com/mikf/gallery-dl), megatools, mediafire_rs, gdown, FFmpeg and Node.js do the actual fetching; each keeps its own license.
- **Development** - pytest and Ruff.

The full acknowledgement list is in [`docs/credits.md`](docs/credits.md).

## License

MIT - see [LICENSE](LICENSE). The engines keep their own licenses; Dredge only
calls their command-line interfaces.
