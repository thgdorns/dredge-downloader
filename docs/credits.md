# Credits and acknowledgements

Dredge exists because of the projects and communities below. Thank you.

## Web panel

- [NiceGUI](https://nicegui.io/) by [zauberzeug](https://github.com/zauberzeug)
  - the local web panel (`dredge-panel`) is built with NiceGUI, and its
  documentation and examples shaped the panel's per-page state, timers and
  background-task handling. NiceGUI is MIT-licensed.

## Console and Python libraries

- [Rich](https://github.com/Textualize/rich) - console output, colours and the
  live lane board.
- [prompt-toolkit](https://github.com/prompt-toolkit/python-prompt-toolkit) -
  console menu and interactive input.
- [pyperclip](https://github.com/asweigart/pyperclip) - clipboard read/write
  fallback.

## Download engines and tools

These do the actual extraction and downloading; Dredge orchestrates them and
they keep their own licenses:

- [yt-dlp](https://github.com/yt-dlp/yt-dlp)
- [gallery-dl](https://github.com/mikf/gallery-dl)
- [megatools](https://xff.cz/megatools/)
- [mediafire_rs](https://github.com/NicKoehler/mediafire_rs)
- [gdown](https://github.com/wkentaro/gdown)
- [FFmpeg](https://ffmpeg.org/)
- [Node.js](https://nodejs.org/)

## Development and testing

- [pytest](https://pytest.org/)
- [Ruff](https://docs.astral.sh/ruff/)

## Upstream projects and notes

The site behaviour notes in [`site-notes.md`](site-notes.md), the workaround
registry in [`../src/dredge/workarounds.json`](../src/dredge/workarounds.json)
and the audit in [`engine-watch.md`](engine-watch.md) record what was learned
from testing against the engines above and from their documentation and issue
trackers, especially gallery-dl's tracker. Any upstream reports follow each
project's contribution policy (see
[`../CONTRIBUTING.md`](../CONTRIBUTING.md#upstream-contribution-policy)).
