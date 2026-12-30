# Site notes

`config/sites.txt` says *what* to do per site. This page says *why* - the site
behaviour each rule works around, so a rule can be judged (and deleted) without
re-discovering the evidence. Dates and versions are where the claim was last
checked.

Rule keys referenced here: `engine=` (the only engine for the host, no
cascade), `native` (yt-dlp's own downloader instead of aria2c), `list=` (the
URL lists flat with `yt-dlp --flat-playlist`), `yt=` (extra yt-dlp arguments),
`tpl=` (output template), `gdl=` (extra gallery-dl options), `folder=` (the
regex that names a collection folder), `rewrite=` (URL shape fixed before the
engines see it).

## Kemono family - kemono.cr / kemono.su / kemono.party / coomer.* / pawchive.pw

- **Partial mirrors.** pawchive.pw carries the original files; the kemono shards
  (`n1`-`n4.kemono.cr`) stopped answering TCP 443, and `img.kemono.cr` only
  serves thumbnails. So a kemono link is fetched from pawchive and the twin is
  never probed (`mirrors.txt`, `probe=` on coomer for its own shards).
- **The two hosts are aliases, not a one-way rewrite.** `alias kemono.cr
  pawchive.pw` makes `/patreon/user/<id>/post/<id>` the *same* download in either
  shape, so a pawchive link whose post was recorded from kemono in the past is
  skipped instead of fetched again (and 404ing, since pawchive never archived
  those files). A plain `<from> <to>` mapping keys only the kemono side, which is
  how a pawchive URL kept looking new.
- **A post can exist while its file does not.** The API returns the post (title,
  description, preview) and gallery-dl warns
  `Incomplete/Missing file import ('pending')`; the file URL answers 404 until
  the mirror imports it. The worker answers `PENDING|gallery-dl` and the pass
  parks the link in `later.txt` - retry skipped once the mirror catches up - and
  never in `offline.txt`: the post itself is alive.
- **A post can also carry only previews, in two different states.** The API marks
  each file `preview_only: true` when the mirror kept the thumbnail but not the
  original; gallery-dl refuses to save a thumbnail under the real filename, logs
  `Skipping … ('preview only')` and exits 0 having fetched nothing.
  - With `Incomplete/Missing file import ('scraped')`, the full files are simply
    not imported yet (they may exceed the archive size limit; the site says
    favoriting the creator can raise it), so the post is parked in `later.txt`
    like a pending import.
  - With **no** such warning the archive considers the post complete while
    holding only previews: the originals are gone (a time-limited post, or a
    mirror purge), no engine can ever fetch them, so the worker answers
    `OFFLINE` and the pass files the link in `offline.txt` - the same outcome as
    a kemono post whose file URLs answer 404.
- **No post-level text sidecar; the sidecar scan handles metadata.** The custom
  `metadata@init` postprocessor was abandoned, so gallery-dl keeps its default
  behavior: nothing is written unless Dredge passes `--write-metadata` (which it
  does when `scan_links = on`). The per-file `.json` sidecars are then read for
  links into `clipboard.txt` and recycled. A text-only post has no files, so it
  leaves no sidecar; when `scan_links = on` its content is read from
  `gallery-dl --simulate --dump-json` and staged without writing a
  `.description`. A text-only post is otherwise `OFFLINE` (nothing to record),
  and a pending or preview-only post is parked/offline with no text.
- **The archive key is the file, not the post**: `patreon_<user>_<post>_<n>`.
  Post-level rows come from `postid=`/`posturl=` splitting a crawl into one row
  per post, which is what makes a re-queue of a creator page add only new posts.
- **A whole-post link covers its page links in one plan.** A `#?page=N` link
  selects one attachment and keeps its own row; a recorded whole-post row does
  not cover it (the row can be partial). But when the post itself is also queued,
  the plan drops the page links: the one post fetch saves every attachment in
  that run. A creator expansion and the post/page links queued beside it
  therefore do not fetch the same attachment twice.
- **An archive row whose file is gone is not a download.** gallery-dl prints
  `# <path>` for every file it skips as already archived; when none of those
  paths exists any more the record is stale, so the worker repeats the run once
  with `-o archive=null` instead of writing an "archived as downloaded" row.
- **A post with no files is offline.** Some posts carry only text (an
  announcement, a link drop). gallery-dl tells the two cases apart by itself:
  a post that is only text is HTTP 200 with no media and no warning, so it
  answers `OFFLINE` and goes to `offline.txt` (no `.description` is kept); when
  `scan_links = on` its text is still read for links through
  `gallery-dl --simulate --dump-json`. A post the mirror has not imported yet
  prints `Incomplete/Missing file import ('pending')` (or `('scraped')`) and
  shows only preview placeholders, so it stays parked in later.txt; preview-only
  posts with no pending warning are offline too.
- **kemono.cr answers 403** to a plain HTTP client (Cloudflare); gallery-dl with
  the exported cookies and its impersonation gets through.
- Creator pages expand into per-post URLs and are crawled one at a time
  (`serial`), because the mirror rate-limits parallel crawls.
- `workarounds.json` carries what should expire from this section: `gdl-flat`
  (the API listing instead of a crawl), `pawchive-redirect` (short post URLs),
  `pawchive-ipv4` and `pawchive-429-404`. The pawchive.pw rule enables the
  redirect follow and the 429-then-404 missing-file treatment with its
  `redirect=1` and `missing429=1` keys.

## e-hentai / ex-hentai - e-hentai.org / exhentai.org

- **Two URL shapes, same originals.** `/g/<gid>/<token>/` is a gallery;
  `/s/<hash>/<gid>-<page>` is one page, which gallery-dl expands **from that page
  to the end of the gallery**, the linked page being item 1 of that expansion
  (a `--range 1` fetch on a `/s/…-3` link saved page 3 only). Quality comes from
  `original` (default on) and `gp`, never from the URL shape.
- **`--range` is positional, so a page fragment belongs on a gallery URL.** The
  page number of a `/s/` link is the `-<page>` suffix after the gid
  (`…/4282853-120` is page 120), but item 1 of its expansion is page 120, not item
  120. On `/g/4282853/<token>/#?page=120` the fragment is the real page and passes
  `--range 120`. A list works too - `#?page=12,34-36` becomes
  `--range 12,34-36`, so twenty queued pages of one gallery cost one parse.
- **The page list is the link's identity.** `#?page=4` and `#?page=4,10` ask for
  different pictures, so `urls.canon` keeps the whole selection (sorted, so
  `10,4` and `4,10` are one link) and the row records what that selection
  produced. It used to keep only the first number, so queueing `4,10` afterwards
  looked like a duplicate of `4` and its new page merged into the `4` row.
- **`gp = "stop"` is the difference between the original and a silent downgrade.**
  `gp` defaults to `resized`: with no GP left the extractor quietly serves the
  1280px webp and says nothing. `stop` aborts instead, `wait` prompts for ENTER
  (fatal in a headless pass), and `limits = null` keeps the quota from stopping
  the run. `exhentai_quality` in `dredge.conf` decides which way Dredge runs:
  `low` (the shipped default) passes `-o original=false` and takes the 1280px
  copy, `high` passes `-o original=true -o gp=stop` so a refusal fails the link
  instead of saving the smaller file. The `-o` wins over `gallery-dl.conf`.
- **`save_gp_peak` waits out the clock instead of paying.** With it on, a gallery
  three to twelve months old is not dispatched during peak hours: the worker
  returns `DEFER|<epoch>`, the pass leaves the line in `queue.txt` and parks just
  that line (not the whole host) until the window closes, then retries it. The
  age comes from the gallery page's `Posted:` time, cached per gallery id in
  `data\state\gallery-dates.json`; an unreadable page simply downloads now.
- **MPV is e-hentai's Multi-Page Viewer, not the video player.** `/mpv/<gid>/<token>/`
  hands gallery-dl every image through `api.php` (`imagedispatch`), one call per
  page with up to three preloaded, so a large gallery costs a handful of requests
  instead of one page fetch per image - which is also what keeps the IP ban away.
  It applies to `/g/` links only, and only when the gallery page offers the viewer
  (`mpv` option, default on): a `/s/` link always walks image pages, and a gallery
  without the viewer falls back to the same walk by itself (the API answers
  `eeenope`). MPV is also the one place gallery-dl can fall back to the 1280px
  copy silently: `_parse_mpv_info` failure logs `Failed to extract original file
  metadata` and carries on with the resized URL.
- **One database, two frontends - and ex-hentai is the superset.** The gallery id
  and token are the same on both hosts (`/g/3342879/0a285f5372/` answers on
  `e-hentai.org` and `exhentai.org`, down to the same `/s/<hash>/<gid>-<n>` image
  page). ex-hentai carries the same galleries **plus** the content e-hentai does
  not allow, so a gallery can exist only there: an all-time gallery (`596447`,
  2013) answers 404 on e-hentai and 200 on ex-hentai. Neither host is a mirror of
  the other worth rewriting to - the queued host is kept.
- **An original is free or paid by age, hour and account - not by host.** EHWiki
  (Downloading): a manual original costs GP **unless** the account is a donator,
  the gallery is newer than 3 months, or it is newer than 12 months and it is
  not peak hours (peak is 14:00-20:00 UTC Monday-Saturday, 05:00-20:00 UTC on
  Sundays). The charge comes out of the Full Image Quota (20 FIQ per MB, 1,000 GP
  buying 1,000 FIQ), and both hosts draw on the same account, so the same gallery
  costs the same on either. The 3.2 MB original that downloaded free overnight
  belonged to a gallery a few days old - inside the three-month window, where
  nothing is charged on either host.
- **A GP failure parks both hosts.** `Not enough GP` and `Falling back to
  non-original downloads` set the same host-quota flag MEGA uses: the link goes
  to `fail.txt`, the pass skips the host for `quota_block_minutes` (60) instead
  of failing the rest one by one. `quota_host()` folds `e-hentai.org` into
  `exhentai.org` because both spend one account's GP.
- **Originals need the login cookies.** A cookie file holding only exhentai's
  anonymous ones (`sl`, `sk`, `yay`, `event`) makes gallery-dl log
  `No username or cookies given; using e-hentai.org` and fall back to the 1280px
  webp; `ipb_member_id` + `ipb_pass_hash` are what unlock the original.
- **Rate limiting is an IP ban, and one ban poisons the whole pass.** The notice
  `This IP address has been temporarily banned due to an excessive request rate`
  is served to anyone on e-hentai (which is what `site_banned()` probes), while
  exhentai 302-loops anonymously. Before `engine=gdl` the failure cascaded into
  yt-dlp's generic extractor, which saved the notice as a ~230-byte
  `.unknown_video` per page. The exhentai.org rule in `sites.txt` carries the
  probe and wording keys (`banprobe=`/`banregex=`, plus `gpfail=`,
  `gallerykey=`/`galleryurl=`, `listpage=`/`listitem=`/`imageurl=`/`listingsize=`
  and `posted=` for the page-list and GP probes). Lanes:
  `serial=2`, because EHWiki publishes no number, only that an IP is banned for
  downloading "too many images simultaneously" or opening "a huge amount of
  connections"; gallery-dl already spaces its requests 2-4 s.
- **Layout lives in `gallery-dl.conf`, not in `sites.txt`** (`gdl=` splits on
  commas and would shred the list):

  ```json
  "exhentai": {
    "directory": ["{tags_artist[0]|uploader|category}", "{title[:247]}"],
    "filename": "{filename}.{extension}",
    "gp": "stop"
  }
  ```

  `{filename}` is the page's own name (`Minase_Iori_02`), so no gid, page number
  or image token reaches the filename. `{tags_artist[0]}` covers the author, with
  the uploader as fallback when the gallery has no artist tag.
- **The title is stored with whatever spacing the site has** - one gallery
  arrived as `Minase Iori  [ Dans AI Art ] [AI Generated]`, two spaces before the
  bracket.
- **Archive rows are `exhentai<gid>_<page>`** in `data\state\gallery-dl.sqlite3`.
  They block a re-fetch of the same page, so replacing a downloaded 1280px webp
  with the original needs those rows deleted first.
- `workarounds.json` → `exhentai-gp-silent` (the silent 1280px fallback),
  `exhentai-ban-probe` (the notice gallery-dl cannot report) and
  `exhentai-page-list` (absolute page selection from the listing pages).

## iwara.tv

- **Pinned to yt-dlp** (`engine=yt-dlp`). gallery-dl's iwara extractor exists but
  yt-dlp's format list is better (see below), and the pin also stops the
  gallery-dl → yt-dlp chain for private videos, where every engine gets the same
  403.
- **The CDN drops connections under parallel load.** `hime.iwara.tv` /
  `mikoto.iwara.tv` answer in 200-400 ms when probed alone, but with 4 lanes x 16
  aria2c connections, single connections time out and aria2c exits 1. The rule
  therefore uses `native`: yt-dlp's own downloader, one connection per file.
  (`-x4` via `yt=` was tried first and still churned.)
- Formats are `preview`, `360`, `540`, `Source`; `Source` is the highest and the
  same file the CDN serves to the browser. No audio-only streams, so
  `-f b` and `-f bv*+ba` pick the same thing.
- `--write-description` (`yt=`) keeps the post text next to the video; that text
  is often where the Mega/Drive links for the full version live.
- Profile and playlist pages are `list=`-expanded (seconds) instead of crawled.
- **A private video is not offline.** yt-dlp says `Private video. Login if you
  have permissions to watch`; the worker answers `PRIVATE|yt-dlp` and the pass
  parks the link in `later.txt` (`retry skipped` when the account changes), not
  in `offline.txt`. The pinned engine means one `FAILED` instead of three more
  engines answering the same 403. On 2026-11-06, 43 `ecchi.iwara.tv` links in
  `offline.txt` were re-checked: 43 were private/login-gated and moved to
  `later.txt`; `wy2rbfkoycrmr803` was a real 404
  and stayed offline.
- `workarounds.json` → `iwara-native` watches the CDN's parallel-load behaviour;
  `iwara-offline-lines` is the rule's `offline=` regex, which moved out of the
  worker on 2026-12-13.

## iwara.ai

- **gallery-dl only** (`engine=gdl`). yt-dlp's Iwara extractor matches
  `iwara.tv`/`ecchi.iwara.tv` only and answers `Unsupported URL` for this host -
  checked against yt-dlp 2026.11.04 and against master's `_VALID_URL`.
- **Folder names use the display name, not the handle.** gallery-dl exposes
  `user.name` as the handle (`user2938287`) and `user.nick` as the display name
  (`abc的二分`, `テーヘン`). The `iwara.directory` template in
  `config/gallery-dl.conf` is `{user[nick]|user[name]|username}`, so new
  downloads land under the display name; `ratzy` happens to have both the same.
  Checked 2026-11-06; existing handle-named folders were left in place.
- **It is not a mirror of iwara.tv**: the same video id on iwara.tv makes the API
  answer `errors.differentSite`. A rewrite in `mirrors.txt` would break every
  link.
- Same backend and the same `acheron`/`mikoto`/`hime` CDN as iwara.tv, so the
  same 403/private behaviour applies to individual videos.
- **Profile links are expanded through the JSON API**, not crawled as one
  gallery-dl playlist: `expand=` matches `/profile/<user>` and
  `/profile/<user>/videos`, `profileurl=`/`profilekey=` look up the user UUID on
  `apiq.iwara.tv`, and `listurl=`/`listkey=` page `/videos?user=<uuid>` (50 per
  page, starting at page 0) into one `/video/<id>` URL per item. The API needs
  `X-Site: www.iwara.ai` and `Referer: https://www.iwara.ai/` (`apiheaders=`).
  The worker stages the new item URLs in `queue-requeue.txt` and returns
  `OK|expanded`, so the profile line leaves `queue.txt` without an archive row.
- `id=` matches the 14-character video id, so `/video/<id>` and
  `/video/<id>/<slug>` stored rows are the same download.
- `workarounds.json` → `yt-iwara-ai` watches for yt-dlp learning the host; the
  day it does, the pin becomes `engine=yt-dlp`.

## ecchi.iwara.tv

- A **separate catalogue**, not a mirror of iwara.tv: video pages are
  `/videos/<id>/<slug>` (plural) and gallery-dl has no extractor for it.
- `rewrite=` turns it into `iwara.tv/video/<id>` so yt-dlp's extractor handles
  it, and *no* `engine=` pin is set on purpose - the rewrite is a URL fix, not an
  engine choice.
- `workarounds.json` → `gdl-ecchi-iwara` tracks the rewrite; it can go when
  gallery-dl extracts `/videos/<id>` as that one video.

## MEGA - mega.nz / mega.io

- `engine=megadl` (megatools). Public links need no login.
- **Account login lives in `mega.ini` at the runtime root**, written by
  Options -> Site-specific -> MEGA (`save_mega_login`/`read_mega_login`).
  megatools reads it from its working directory (`paths.root`), so Worker no
  longer passes `--ignore-config-file` (that flag came from the first
  megatools invocation, `80a39ac`); without `mega.ini` public links stay
  anonymous, and `--no-ask-password` still keeps a lane from prompting.
  Use megatools **1.12.3+**: 1.12.0 (2026-05) modernised the protocol for the
  current mega.nz accounts (`^!keys`, v2 signup), and 1.12.1 added 2FA codes
  and `passwd`; older 1.11.5 fails login on new accounts. The startup engine
  update installs the latest win64 zip from xff.cz when it is newer.
- **megatools folder `dl` is skip-existing, not move-aside.** megatools 1.12
  continues after `ERROR: File already exists at <path>`, skips the existing
  file, downloads the missing ones and exits 1 because of the conflict. That
  is the engine's own no-overwrite behaviour: Worker keeps the existing files
  and records them (plus the newly written files) in the row, and accepts the
  conflict-only exit 1 as success. It must never rename files aside and
  rerun the folder - the retry's fresh files became the next run's conflicts
  and ping-ponged `01 (1).png` ... `01 (21).png` every ~3 minutes. Only a
  single-file link is retried at a free name, bounded by
  `_AUTO_RENAME_WATCHDOG` (3 attempts) with a watchdog line on exhaustion.
- **A wrong decryption key is INVALID, never OFFLINE; a multi-top folder is
  OFFLINE.** megatools 1.12.3 reports a file whose `#key` does not decrypt as
  `Invalid key` and a full folder download as `Nothing in the folder ... could
  be read (wrong key in the link?)`; those park the link in fail.txt with a
  wrong-key lane message. A folder that prints `EXP folder fs has multiple
  toplevel nodes? Weird!` is gone/unreadable (browser says offline), even
  though megatools also warns `malformed attributes` for the skipped nodes, so
  that answer sets `_gone` and moves the link to offline.txt.
- **A rejected login is FAILED, not OFFLINE.** `Can't login to mega.nz: API
  call 'us' failed: Server returned error ENOENT` shares the ENOENT wording
  with the node-gone answer below, so the worker checks for the login error
  first and leaves the link retryable; fix the credentials in the panel.
- A `/file/<id>#<key>` link is one file and stays flat in the destination.
  A `/folder/<id>#<key>` link is named from MEGA before download: Worker runs
  metadata-only `megatools dl --list --no-ask-password <link>` (same cwd and
  `mega.ini` as the download), reads the first `<link> <name>/` line and writes
  to `<queue destination>\<root name> [<handle>]\`. The new folder always
  goes inside the queue line's destination: a link scanned from a sidecar's
  `.json` or `.description` in `Author\PostId` stays there as
  `Author\PostId\<root name> [<handle>]`, and `Hurry-Workshop\176199106`
  becomes `Hurry-Workshop\176199106\<root name> [<handle>]`. With no override
  it lands at `<dest>\<root name> [<handle>]`. The handle suffix prevents two
  folders with the same server name from colliding. If listing fails (wrong
  key, login, quota, timeout) or yields no usable name, Worker logs
  `[mega-name] ... - keeping current destination`, leaves classification to
  the real download, and keeps the queue destination unchanged (the older
  author/handle naming). A subfolder link uses the selected folder's name and
  handle.
- **Transfer quota is per IP and resets**: megatools sleeps for minutes per
  chunk after a 509, which would hold a lane. The worker stops the process and
  records `FAILED`, so a later run retries.
- **ENOENT is a dead link, not a quota problem.** MEGA's `g`/`f` call answers
  `Server returned error ENOENT` when the node was deleted or the link is
  broken; no retry can fix it, so the worker answers `OFFLINE` (offline.txt).
  `megadl` words it as a download failure, which is why it used to sit in
  fail.txt forever.
- **MEGA `g` object errors and `EBLOCKED`.** megatools 1.12.3 turns the API's
  object-form `ETOOMANY` (`{"err": -6, ...}` on a public file `g` call, which
  the SDK calls a download-context ToS block) into `Can't determine file size`;
  both that and `EBLOCKED` are permanent unavailable links, so Worker sets
  `_gone` and they go to offline.txt. The panel's `check mega offline` probe
  uses `dl --list`, treats those plus ENOENT and `multiple toplevel nodes` as
  offline, and leaves wrong-key responses (`malformed attributes` without the
  multi-top error / `wrong key`) as unknown so a bad key is never moved to
  offline.txt.
- **Three MEGA answers that look alike but are not** (checked with a live
  folder by changing its key):

  | message | meaning | verdict |
  |---|---|---|
  | `invalid Mega download link` | no key, or a key that is not 22 chars - never reaches MEGA | `INVALID` → fail.txt |
  | `Skipping FS node … malformed attributes` | the folder answered, the **key is wrong** | `INVALID` → fail.txt |
  | `EXP folder fs has multiple toplevel nodes? Weird!` | the folder is gone/unreadable (browser says offline) | `OFFLINE` → offline.txt |
  | `API call 'f'/'g' failed: ENOENT` | the node is **gone** | `OFFLINE` → offline.txt |

  So a wrong key is never mistaken for a dead folder. A public sample can be
  checked without megatools: `POST https://g.api.mega.co.nz/cs?id=0` with
  `[{"a":"g","p":"<handle>"}]` gives `[-9]` for a deleted file and a file
  object for a live one.
- **One quota answer parks the whole host in that pass.** The quota belongs to
  the IP, so the remaining MEGA links cannot succeed either; the pass records
  the failing link, then skips the host until `quota_block_minutes` (default
  60) have passed, saying so once. The parked links stay in queue.txt rather
  than being written to fail.txt one by one, and the pass idles instead of
  re-dispatching them until the window ends. `EBLOCKED` counts as the same
  thing. Partial data stays in
  `.megatmp.<id>` files and resumes.

## MediaFire - mediafire.com

- `engine=mdrs` (mediafire_rs). `/folder/<key>/<Folder_Name>` carries the
  collection name (`folder=` regex); `/file/<key>` is a single file and stays
  flat. Without the regex the generic "a path segment that reads as a name" rule
  skips names that look like filenames (`My.Album.Name` would lose its folder).

## Google Drive - drive.google.com / docs.google.com

- `engine=gdown`. `/file/d/<id>`, `/open?id=<id>` and `?id=<id>` all work;
  `-c` resumes a partial file and skips a finished one.
- **A folder link must reach gdown as `/drive/folders/<id>`.** gdown only
  auto-detects that shape: `folderview?id=<id>` and `/drive/u/<n>/folders/<id>`
  are taken for files. The `rewrite=` regex in `sites.txt` normalizes both
  before the engine sees them, so no `--folder` flag is needed (gdown 6.5.1
  says the flag is deprecated). The archive key follows the rewrite, so
  `folderview`, `/drive/u/<n>/folders/` and `/drive/folders/` share one row.
  The folder's own name is what the destination
  folder is called: `-O` ends with a separator, so gdown creates
  `<dest>\<folder name>`, and the first `To:` line tells Dredge the folder it
  created.
- **Short links are resolved before the rule lookup.** `config/shorteners.txt`
  lists goo.gl, bit.ly, ...; `resolve_short_url` follows the HTTP redirect first.
  `goo.gl/jkGHi0` becomes `drive.google.com/drive/folders/...`, so the drive rule
  selects gdown. The engines cannot do this themselves: gdown reads `jkGHi0` as
  a folder id and 404s, yt-dlp's generic pass errors, gallery-dl says
  `Unsupported URL`.
- gdown prints the filenames before fetching; `engines.run` gives child
  processes `PYTHONIOENCODING=utf-8`, so a Drive folder with Japanese names does
  not die on the Windows ANSI code page.
- Two refusals look alike but are not: `Cannot retrieve the public link` means
  either "deleted" or "this file's access limit is spent". gdown words both the
  same way, so `file_gone()` asks the download endpoint itself (a one-byte
  range: 206 = alive, 404 = deleted), using the drive rule's `goneid=` and
  `goneurl=` keys in `sites.txt`. A deleted file is `OFFLINE`; a throttled one
  is `FAILED` with a lane note, retried later. The "too many users have viewed"
  quota is always temporary.
- gdown rewrites the cookie file it is given, so it gets a throwaway copy of
  `config/cookies.txt`. gdown 7.0.1 sends a current Chrome User-Agent by
  default; Dredge no longer passes `--user-agent` (2026-12-30).
- **Anonymous first, cookies only as a fallback.** The engine is for public
  folders. Asking Drive as the logged-in account turns "public but not shared
  with me" into an empty listing: exit 0, `Download completed`, nothing on disk,
  and the pass records a bare `FAILED` with no reason (2026-11-07: 34 folders in
  one pass, one of them 1.16 GB). So the anonymous run is the default; the jar is
  used only when that fails (an error, or a folder listing with no files), which
  is the one case it helps with, a private link. On 2026-12-13 the fallback was
  doing real work: two `Hurry-Workshop` folders had files refused anonymously
  and the cookie pass fetched them (60 and 82 files on disk), so the jar stays.
- `workarounds.json` → `drive-folderview`, `drive-gone-probe` and
  `drive-cookie-copy` watch those three gdown behaviours; each can go when gdown
  handles the case itself.

## YouTube - youtube.com / youtu.be

- `native`: aria2c opens `-x` connections *per DASH fragment*, so a 900 MB video
  turns into thousands of connections and is slower than yt-dlp's downloader.
- `key=v` is the identity: the video id lives in the query, and without it
  `?t=30&list=...` variants looked like new videos. `youtu.be/<id>` is the same
  video under another name (`also=`).
- YouTube's click-tracking cookies (`ST-*`) are dropped on export
  (`cookiedrop=`).
- JS challenges need node (or deno); without one, some formats are missing.
- `--write-description` (`yt=`) stores the description next to the video.
- **Playlists and channel links are expanded, not downloaded as one crawl.**
  `list=` matches `/playlist`, `/@handle` with its videos/shorts/streams/live/
  playlists tabs, `/channel/<id>`, `/c/<name>` and `/user/<name>` (with optional
  tabs). yt-dlp's flat listing returns the item URLs in seconds; the worker
  stages them in `queue-requeue.txt` with `OK|expanded` and the next pass
  downloads them individually. Single videos (`/watch?v=`, `/shorts/<id>`,
  `/live/<id>`) do not match and keep the normal download path.
- `workarounds.json` → `yt-native-youtube` and `yt-st-cookies` track the two
  downloader/cookie workarounds.

## Nicovideo - nicovideo.jp / nico.ms

- **yt-dlp is the only engine that has it.** gallery-dl has no niconico video
  extractor - only `seiga.nicovideo.jp` images (checked gallery-dl 1.32.19,
  2026-11-06). The rule is pinned `engine=yt-dlp`, so gallery-dl is not tried.
  yt-dlp covers `niconico`, `niconico:playlist`, `niconico:series`,
  `niconico:channel`, `niconico:live` and `NiconicoUser`.
- `/watch/<id>`, `/shorts/<id>` and `sp.nicovideo.jp` all match the extractor;
  `nico.ms/<id>` is the shortener for the same video, hence `also=nico.ms`.
  `id=[a-z]{2}\d+` folds both shapes into the same archive key, so pasting the
  short form after the long form is not a second download.
- **Descriptions.** `--write-description` (`yt=`) writes the post text as plain
  UTF-8 next to the video: `<uploader>/<title>.description` (checked with yt-dlp
  2026.11.04 on `sm9`). Playlist metadata is written by default
  (`--write-playlist-metafiles` is on), so a mylist or series also leaves its own
  `.description` through the `pl_description` template - same extension, no
  separate rule. `tools/url_scan.py` already reads `.description` by default, so
  there was nothing to add there.
- **Economy mode is gone - do not add a peak-hour block.** The time-of-day
  quality cap for free and logged-out users was abolished on 2024-03-01 15:00
  JST ([official notice](https://blog.nicovideo.jp/niconews/215661.html)).
  Since then free/logged-out users get up to 720p at any hour and premium gets
  1080p; the old windows (weekdays 18:00-26:00, weekends/holidays 12:00-26:00)
  no longer exist. nndownload's README still says "12 PM - 2 AM JST" and is
  stale.
- The API still lists a `qualityLevel: 0` rendition (`video-h264-360p-lowest`,
  labelled 低画質) beside the normal one (`qualityLevel: 1`), but it is an
  alternate track, not the one yt-dlp picks while a normal track is available.
  If a peak-hour mode ever returns, the tell is a chosen format id containing
  `-lowest`; that is the point to fail the download instead of accepting it.
- `native` is not set. Nicovideo serves HLS (m3u8) with separate video/audio, and
  live `ytdlp.conf` already uses yt-dlp's own downloader for everything
  (`--downloader native`, aria2c disabled 2026-12-17). So aria2c never touches
  nicovideo - the lane log says `[hlsnative]`, and a live process check during a
  nicovideo batch showed only `yt-dlp.exe`, no `aria2c.exe`. The concurrency knob
  is `-N 4` (HLS fragments) from the same config.
- **`serial` keeps one nicovideo download at a time.** Without it, four lanes
  each run `-N 4`, so up to 16 fragment connections hit the CDN at once;
  nndownload explicitly warns that multiple download sessions on one connection
  get temporary blocks or throttling. Serial drops the ceiling to the four
  fragments of the single active video. If that ever proves too much, a
  per-host `yt=-N,2` is the next step; aria2c is not involved either way.
- `workarounds.json` → `gdl-nicovideo-pin` watches for a gallery-dl niconico
  video extractor.

## n.sfw.video

- **Generic yt-dlp tier only.** There is no dedicated yt-dlp or gallery-dl
  extractor; the generic tier reads the page and exposes 480p/720p/1080p MP4
  plus the full description. There is no `engine=` pin, because a pin skips the
  generic tier and the dedicated tier has no extractor for this host.
- `--write-description` writes `<title>.description` beside the video.
- **The library is its own named destination**, not a folder template: `dest=n.sfw.video` in `sites.txt` selects `[dest:n.sfw.video]` from `dredge.conf` (`E:\Downloads\n.sfw.video`, layout `flat`). It is listed among the custom destinations in the web panel's Options → Storage subtab, and the destination's sites are managed in the Site destinations subtab. Because it sits on the default destination's drive, the drive fallback moves it with the same tree (`G:\Downloads\n.sfw.video`, `D:\Downloads\n.sfw.video`).
- **`-S res` is required.** The generic extractor marks the LQ rendition
  `quality=1`; yt-dlp's default `b` then picks LQ. Sorting by resolution picks
  1080p (480/720/1080 carry real heights).
- **One flat folder per drive for now; author subfolders are the planned
  layout.** With no `%(uploader)s` template, a video and its `.description` sit
  side by side in `n.sfw.video/`, on every drive alike. The author is not
  exposed to the engine: the page has a `block-user` block linking to
  `/members/<id>/` (for example `ratzy`), but the generic extractor leaves
  `uploader` empty. When a dedicated extractor exposes the author, add
  `%(uploader)s/` — the display name, not the handle — to the destination's
  template and file the existing videos into those folders, inside each drive;
  never move files between drives to do it. `workarounds.json` → `nsfw-video-generic` watches
  for that extractor.
- `workarounds.json` → `yt-generic-quality` watches the quality labelling that
  makes `-S res` necessary.

## SpankBang

- The extractor reports the video id as the title (`41aiv`), so files were named
  after the id. The `spankbang.com` rule's `yt=` arguments in `sites.txt` run
  `--parse-metadata` to copy the real title out of the URL slug and
  `--replace-in-metadata` to turn `+` back into spaces (`\040` is the regex
  replacement for a space because `yt=` tokens are comma-separated and cannot
  contain one). Keeping both on the host rule instead of `ytdlp.conf` /
  `ytdlp-generic.conf` means no other site (including its generic-tier runs) runs
  the SpankBang regex or the global title `+` replacement (2026-12-30).
- `workarounds.json` → `spankbang-title` watches for the extractor reporting the
  real title.

## Pixiv - pixiv.net

- **Artwork pages are images, so gallery-dl is the only engine that can fetch
  them.** yt-dlp has no pixiv extractor: the generic tier answers
  `Unsupported URL: .../artworks/<id>`, which is why a failure used to appear
  with no reason at all. `sites.txt` pins `pixiv.net engine=gdl` so the attempt
  and its error are visible.
- **gallery-dl needs a refresh token; cookies alone are not enough.** Its docs
  say OAuth is *necessary* for pixiv. Without a token every link stops at
  `AuthenticationError: 'refresh-token' required`, even with a valid
  `config/cookies.txt` and a logged-in browser.
- **`oauth=pixiv` makes Dredge run the login flow itself.** When a link on that
  host comes back asking for a token, the pass stops the lane board, runs
  `gallery-dl oauth:pixiv` in the console (it prints a URL, then asks for the
  `code` from the browser's Network tab), and retries the same link. Once per
  site per pass, so a cancelled flow cannot loop: the retry is the second and
  last chance, after which the link is recorded as failed. gallery-dl writes the
  token to its own cache (`extractor.oauth.cache` defaults to true), so nothing
  is copied into `config/gallery-dl.conf` — a token there is optional and only
  needed if the cache is unwritable.
- **`id=\d{6,}` makes `/artworks/<id>` and `/en/artworks/<id>` one post.**
  `canon` keeps the language prefix (`/en/`), so without the id rule the same
  post is a different link in each shape and gets downloaded twice — 1062 of the
  older archive rows were keyed with `/en/`, which is what made retried links
  look new. `build_plan` now also drops a second shape of the same id in one
  queue, and `downloads.tsv` lookups match through the id.
- **A profile link carrying `illust_id=` is that artwork.** Copying a thumbnail
  from a user's grid gives
  `…/users/<user>?p=9#ppixiv?view=illust&illust_id=<art>&page=3`; the path is the
  *user* page, so keying on it made every such link the same download (and the
  id rule matched the user id). `rewrite=` turns it into
  `/artworks/<art>#ppixiv?page=3` before anything else, and `canon`/`seen_id`
  apply the same rewrite so the identity is the artwork, not the profile.
- **Ugoira downloads become a video, not a zip.** gallery-dl's own `--ugoira`
  flag activates the converter (`--ugoira vp9` for the smaller webm, `--ugoira
  copy` for the original frames). It is on the command line because a
  config-level `postprocessors` list is overridden whenever `--Print-to-file`
  is used, and that is how Dredge asks gallery-dl which files it wrote. ffmpeg
  converts the frames and deletes them; the result is one file, so the filename
  has no page suffix.
- **WebM/VP9, not MP4, and why.** Measured on a 134-frame ugoira (329×420):
  `mp4` → 3.35 MB h264 at CRF 23 **and 328 px wide**, because the postprocessor
  crops odd dimensions for x264; `vp9` → 5.83 MB VP9, no crop (the default low
  output); `vp9-lossless` → 14.22 MB, bit-exact (`ugoira_quality = high`);
  `copy` → 31.11 MB of MJPEG in an mkv (bit-exact, largest, and mkvmerge is not
  installed so the accurate-timecode mode is unavailable). WebM is the best
  quality-per-byte and keeps the original size.
- **`#ppixiv?page=N` is one page, and a link without one means page 1.** The
  number is what the viewer shows, so it goes to gallery-dl's 1-based `--range`
  unchanged (`page=5` → the fifth image, `p4`). `page=1` in the pixiv rule makes
  a bare `/artworks/<id>` link the *first picture* instead of the whole post.
  The page is part of the identity — `canon` keeps it as `…artworks/<id>?page=N`
  and the id becomes `id:pixiv.net:<id>#pN` — so pages 3 and 5 of one post are
  two downloads, while the same page twice is one.
- **Filenames always carry the page: `<title> <id>_p<num>`.** `extractor.pixiv.filename`
  in `config/gallery-dl.conf` is `"{title} {id}_p{num}.{extension}"`, so a
  single-file post is `…_p0` too; with every pixiv link now being a page, hiding
  the number on single-page posts only made the naming inconsistent.
- The `#ppixiv` fragment is what carries the page, so it is *not* discarded:
  `canon` turns it into `?page=N` and the worker reads it from the URL handed to
  the engine (`dl_url` keeps the fragment). A fragment with no `page=` is still
  ignored, and fragments are load-bearing elsewhere too — a MEGA link's
  `#<key>` is the decryption key.
- Bookmark listings (`bookmark_new_illust.php?...`) are pages, not posts; they
  only work with the token too and expand into many artworks.
- `workarounds.json` → `yt-pixiv-pin` (yt-dlp has no pixiv extractor).

## Fantia - fantia.jp

- **Fanclub pages are expanded, not downloaded as one crawl.** `expand=` matches
  `/fanclubs/<id>`, `pageurl=` lists `/fanclubs/<id>/posts?page=N`, and
  `itemlink=` extracts `/posts/<post_id>`. Every post then downloads as its own
  URL and gets its own `downloads.tsv` row (`fantia.jp/posts/<id>`), so an
  interrupted crawl cannot lose the whole fanclub's record and an update only
  stages new or parked posts.
- **Paid/plan-locked content is parked, not failed.** gallery-dl warns
  `Unable to download 'catchable'/'uncatchable' files from ...` when content is
  not visible to the current account. The rule `locked=` matches that warning:
  visible files are recorded, the post URL goes to `later.txt` (like a pawchive
  pending post), and `skip=true` keeps existing files from becoming `.1`/`.2`
  copies. Retrying a recorded partial keeps its skip line as the marker until a
  complete retry clears it, and the archive fold grows the same post row with
  the newly unlocked files.
- **A partial retry skips every file already in its downloads.tsv row.**
  `retryfilter=post_file` makes the worker read the post's row and pass
  gallery-dl a `--filter` expression excluding its recorded
  `{post_id}_{file_id}` stems. Files previously downloaded - including ones
  deleted from disk - stay filtered out at extraction; only files the row does
  not know are fetched. If the filter removes every file, the retry is a no-op
  success instead of looking like a text-only post; `downloads.tsv` remains the
  persistent record.
- Locked/partial state is URL-level pending state in `later.txt`, not a per-file
  archive. The console/panel retry-skipped action keeps recorded partial rows in
  `later.txt` while queueing them so the planner retries them with `skip=true`.

## The generic tier (last yt-dlp pass)

- Not a default: only hosts listed in `generic-sites.txt` may reach it
  (`strict`), because a generic pass happily saves the page itself.
- `-f b/bv*+ba`: prefer a pre-merged file, merge best video+audio as fallback
  (some pages have no pre-merged format at all).
- `workarounds.json` → `yt-generic-playlist` (related-video grids),
  `yt-generic-quality` (LQ marked `quality=1`) and `yt-generic-hls` (segments
  saved separately).

## Where this knowledge can be shared

- **Here.** `config/sites.txt` carries the rules and their comments; this page
  carries the reasons; `src/dredge/workarounds.json` carries the ones that
  should expire and is audited by `python -m dredge.watch`. Code-level
  workaround helpers (where the engine has no option) live together in
  `src/dredge/worker_workarounds.py`, grouped by workaround id.
- **gallery-dl.** Its *Supported Sites* list is generated from the extractors,
  so a host only appears there once an extractor exists (a PR to
  `gallery_dl/extractor/`). Their wiki has a **Custom Site Support** page for
  sites that are clones of an existing extractor - a JSON `extractor` block -
  which is the cheap way to publish "this site behaves exactly like that one".
  Site *behaviour* (partial mirrors, 403s, pending imports) belongs in an issue.
- **yt-dlp.** Same shape: a wiki *Supported sites* page, and the sanctioned way
  to publish support for a host upstream does not cover (iwara.ai) is a
  **plugin** package - code under `yt_dlp_plugins/extractor/`, published with
  the `yt-dlp-plugins` topic - rather than a patch nobody asked for.
- Neither project documents "this mirror is incomplete" anywhere central; those
  findings belong in an issue comment (with the URL, the message, the date) and
  in a page like this one.
