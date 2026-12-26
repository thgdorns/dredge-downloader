# Workaround audit - 2026-12-13

One pass over every entry in `src/dredge/workarounds.json`, asking the same
question: can the engine do this itself (a flag, an engine config key, or a
regex in Dredge's URL handler), or does it need code?

Verdicts:

| verdict | meaning |
| --- | --- |
| `config` | already a `sites.txt` rule or an engine config/CLI option; no Dredge logic beyond passing it through. These are engine tuning (`native`, `--ugoira`, a pin), not a missing engine feature |
| `config+helper` | the site rule drives a small Dredge helper that the engine has no equivalent for |
| `code` | no engine option exists; the workaround is Dredge logic |
| `retired` | replaced by an engine option and removed from the registry |

Checked against: gallery-dl **1.32.22**, yt-dlp **2026.12.12.235104**, gdown
**6.5.1**, megatools **1.11.5.20250706**.

| id | verdict | problem | workaround / why it stays |
| --- | --- | --- | --- |
| `gdl-flat` | `config+helper` | gallery-dl has no list-only mode; a creator page is a full per-post crawl | iwara: `yt-dlp --flat-playlist` (`list=`); iwara.ai: the site's JSON API (`profileurl=`/`listurl=`); kemono family: the site's JSON `api=`. `gallery-dl --help` still has no `--list`/`--flat` |
| `yt-iwara-ai` | `config` | yt-dlp's Iwara extractor only matches iwara.tv | `engine=gdl` pin. Re-checked today: yt-dlp still answers `Unsupported URL` for iwara.ai |
| `gdl-ecchi-iwara` | `config` | gallery-dl routes `/videos/<id>` to `IwaraTagExtractor` and crawls the feed | `rewrite=` to `iwara.tv/video/<id>`. Re-checked on 1.32.22: still `IwaraTagExtractor` |
| `yt-locale` | `config` | locale tube hosts fall to the generic extractor | `lang` entries in `mirrors.txt` + the two-letter-subdomain regex in `urls.lang_host`. Re-checked: `br.youporn.com` still extracts as `generic` |
| `yt-native-youtube` | `config` | aria2c opens `-x` connections per DASH fragment | `native` in the YouTube rule; measured 74.8 s vs 45-47 s |
| `yt-st-cookies` | `config` | hundreds of `ST-*` cookies overflow the Cookie header | `cookiedrop=ST-*`; the exporter drops them. yt-dlp has no cookie-name filter |
| `yt-final-file` | `code` | yt-dlp can exit 0 with only DASH fragments after a merge is interrupted | the verdict reads the `after_move:filepath` manifest (or stdout), not a directory scan; no verify-on-success flag exists |
| `nsfw-video-generic` | `config` | no dedicated extractor; generic tier exposes no uploader | generic tier, `tpl=` flat folder, `-S res`, trailing-slash rewrite |
| `pawchive-ipv4` | `config+helper` | pawchive's AAAA records black-hole; gallery-dl waits out each IPv6 timeout | `ipv4` passes gallery-dl `-4` (CLI-only, no per-host config key); `_force_ipv4()` wraps the API/redirect HTTP |
| `pawchive-429-404` | `config+helper` | a missing file answers 429 and then 404; gallery-dl sleeps and Dredge deferred the host | `gdl=` lowers `sleep-429`/retries/timeout; the worker treats a 429 that also appears in the 404s as a dead file |
| `pawchive-redirect` | `code` | short `/<service>/post/<id>` URLs 302 to the canonical page and every engine says Unsupported URL | one redirect follow, then rerun the chain. `gallery-dl -G` still says Unsupported URL (tested) |
| `iwara-native` | `config` | iwara's CDN drops connections under 4x16 aria2c | `native` + `engine=yt-dlp` |
| `iwara-offline-lines` | `config` | yt-dlp words deleted/processing iwara videos as "may need login" or "No video formats found" | the rule's `offline=` regex; the worker compiles any site's pattern. Moved out of the worker on 2026-12-13 |
| `exhentai-gp-silent` | `config` | without GP gallery-dl silently serves the 1280px copy | `gp=stop` in `gallery-dl.conf`; `quality=exhentai` chooses `-o original=true`/`false` |
| `exhentai-ban-probe` | `config+helper` | the rate-limit notice never reaches gallery-dl ("Failed to extract gallery token") | `banprobe=` page + `site_banned()`; no engine option reports it |
| `exhentai-page-list` | `config+helper` | `--range` is positional from the crawl start, not the gallery page number | `itempage=` + the listing scrape (1 request per 20 pages instead of 2 per page) |
| `drive-folderview` | `config` | gdown auto-detects only `/drive/folders/<id>`; `folderview?id=` and `/drive/u/<n>/folders/` are read as files | the `sites.txt` rewrite normalizes both shapes; no Dredge arg is needed (gdown 6.5.1 deprecates `--folder`) |
| `drive-gone-probe` | `code` | gdown says "Cannot retrieve the public link" for deleted and throttled files | one-byte range probe: 404 deleted, 206 alive; gdown has no distinguishing flag |
| `drive-cookie-copy` | `code` | gdown rewrites the cookie file it is given | throwaway copy of `cookies.txt`; the cookie fallback is used in production (two Hurry-Workshop folders, 60 and 82 files, on 2026-12-13) |
| `yt-generic-playlist` | `config` | a related-video grid reads as a playlist | `keep=1` / `yt=--playlist-items,1`; generic extractor fix would retire it |
| `yt-generic-quality` | `config` | generic marks the low-quality rendition `quality=1` | `yt=-S,res` |
| `yt-generic-hls` | `config` | an HLS trailer is saved as every 5-second segment | `min=1M` (engine `--min-filesize` + post-check) |
| `spankbang-title` | `config` | the extractor reports the video id as the title | `--parse-metadata` + `--replace-in-metadata` in `ytdlp.conf` |
| `yt-pixiv-pin` | `config` | yt-dlp has no pixiv extractor | `engine=gdl` pin |
| `gdl-nicovideo-pin` | `config` | gallery-dl has no niconico video extractor | `engine=yt-dlp` pin |
| `pixiv-ugoira-pp` | `retired` | a config-level postprocessors list is overridden by `--Print-to-file` | replaced by gallery-dl's `--ugoira vp9-lossless`/`--ugoira vp9` CLI flag. The deployed `gallery-dl.conf` keeps the old entry only for the engine that is already running; the new code disables it with `-o extractor.pixiv.postprocessors=null` |

## What changed in this pass

- `iwara-offline-lines` moved from a hardcoded `worker.py` regex to a new
  `offline=REGEX` key on the iwara rule. The worker now compiles the matched
  site rule's pattern; the wording is site data, not a host branch.
- `pixiv-ugoira-pp` retired: `_pixiv_ugoira_quality()` now returns
  `--ugoira vp9-lossless` (high) or `--ugoira vp9` (low) plus
  `-o extractor.pixiv.postprocessors=null`. High is now a bit-exact webm
  (the measured 14.22 MB version), not the 31 MB mjpeg-in-mkv copy. The
  override is a transition shim: the deployed `config/gallery-dl.conf` still
  carries the old extractor-scoped entry for the engine that is already
  running, and removing it now would make that engine save ugoira as a zip
  until the next restart. Once Dredge is restarted, the config entry can be
  deleted.
- Verified with `--simulate -v` on artwork `141990693` (a real ugoira in the
  archive): with the old config entry present, `--ugoira vp9` alone shows
  `Active postprocessor modules: [UgoiraPP, UgoiraPP, MetadataPP]`; adding the
  `-o ...=null` override brings it back to `[UgoiraPP, MetadataPP]` next to
  `--Print-to-file`. The old `-o ugoira=webm` only set an option; it did not
  activate the converter.
- `yt-final-file` now reads the `after_move:filepath` manifest (or stdout) as
  the verdict. `_yt_media()` replaces the directory-signature scan in every
  yt-dlp tier; the manifest names the media file the engine finished.
- `gdl-post-description` was abandoned: gallery-dl keeps its default behavior,
  and the sidecar scan (`scan_links`) reads the per-file `.json` sidecars for
  links and recycles them. There is no post-level text sidecar; a text-only post
  is parked as `EMPTY`, and a pending/preview post is parked/offline with no text.
- `pawchive-ipv4` uses one `_force_ipv4()` context manager for the two
  `socket.getaddrinfo` swaps instead of duplicating the patch.
- `drive-folderview` is now pure `sites.txt`: one `rewrite=` normalizes both
  `folderview?id=` and `/drive/u/<n>/folders/` to `/drive/folders/<id>`, and the
  `--folder` argument was removed because gdown 6.5.1 auto-detects that shape
  (it warns the flag is deprecated).
- `megadl-folder-name` was abandoned. MEGA folder links keep megatools' default:
  the contents go straight into the destination, with no decryption and no id
  folder. An author subdirectory comes from the queue line destination
  (`URL<TAB>Author`), so a link lands in `<dest>\<Author>\`. `mega.py`, its
  test and the `cryptography` dependency were removed.

## Decisions

1. **Restart to apply the code changes.** The running engine still uses the old
   ugoira options and the hardcoded iwara regex; both are harmless because the
   old config entry and the old regex are still there. After the restart the old
   pixiv postprocessor entry in `config/gallery-dl.conf` can be deleted.
2. **Generic-tier rules stay per-site.** `-S res`, `--playlist-items 1` and
   `--min-filesize 1M` are not moved to `ytdlp-generic.conf`; they apply only to
   the sites we know produce junk around the wanted video, in `sites.txt`.
3. **Pins** (`yt-pixiv-pin`, `gdl-nicovideo-pin`, `yt-iwara-ai`) are coverage
   facts, not behaviours likely to change; manual re-check yearly.
