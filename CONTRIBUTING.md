# Contributing

Thanks for helping. A few ground rules keep the project safe and reviewable.

## Setup

```bash
python -m venv .venv
.venv/bin/pip install -e ".[dev]"
ruff check .
pytest
```

Run `ruff check .` and `pytest` before pushing: the suite is offline, so it
takes a fraction of a second.

## What to contribute

- **Bug reports**: the URL shape (redact the id if needed), the engine
  (yt-dlp/gallery-dl/...), its output and what dredge recorded. A failing test
  is even better.
- **New site knowledge**: a `sites.txt` example line plus a test for the URL
  shape; never hard-code a host in Python.
- **Porting**: the PowerShell implementation in `legacy/` is the reference.
  Port pure logic first (URLs, rules, records, archive) with golden tests
  comparing both implementations.

## Workaround methodology

The default is **config first**:

- **Host-specific data belongs in `config/sites.txt`.** Host quirks, URL
  rewrites, extra engine options, probes and flags go on that host's rule
  (`yt=`, `gdl=`, `rewrite=`, `offline=`, `ipv4`, `redirect=1`, `missing429=1`,
  probe regexes/templates, ...). Never hard-code a host, regex, probe URL or
  flag in Python.
- **Engine-wide behavior belongs in the engine config** (`ytdlp.conf`,
  `ytdlp-generic.conf`, `gallery-dl.conf`, `dredge.conf`). Never put a one-site
  workaround in a shared engine config "just in case": host rules load site
  arguments only for that site and tier. Avoid a separate per-site config file
  when a `sites.txt` key already does the job.
- **Code only when the engine has no option.** Keep the helper in
  `src/dredge/worker_workarounds.py`, grouped by workaround id with a comment
  naming its `workarounds.json` entry. `worker.py` only orchestrates and calls
  the helper; it does not carry host branches. Register every workaround with
  `where` and a falsifiable `retire_when`.
- **Prefer rule flags over global checks.** A workaround that only applies to
  one site's behavior is gated by a key on that rule (`ipv4`, `redirect=1`,
  `missing429=1`, `gp=peak`, ...); shared code handles the generic mechanism.
- **Shims are temporary.** Remove a transition override (old config entry plus
  its runtime `null` override) after the next verified restart. When an engine
  fixes the cause, delete the workaround, its config, its registry entry, tests
  and docs in the same change - do not leave dead tiers or redundant flags.

## Upstream contribution policy

Some projects forbid AI-assisted contributions, and this project is written
with AI help. Check a repository's `CONTRIBUTING` / `.NO_AI` before posting
anything there.

- **yt-dlp** has a full no-AI / no-LLM policy: issues, comments, reviews,
  translations and pull requests are all off-limits to AI agents. Do not open
  anything against that repository, and do not comment on existing reports.
  Dredge notes yt-dlp problems in its own tracker instead.
- **gallery-dl** refuses AI-generated *code* in pull requests (reports are not
  covered). Active development moved to Codeberg, where new PRs belong.
- **mediafire_rs** has no such policy.
- For anything else, read the policy first; assume a ban until you have read
  the file.

## Rules

- No secrets: cookies, `netrc`, tokens, personal URLs and logs never go into a
  commit. `.gitignore` covers the usual paths, but check `git diff` first.
- No downloaded media in the repository.
- Keep functions pure and testable where possible; I/O at the edges.
- Match the existing style: type hints, `from __future__ import annotations`,
  no new runtime dependencies without a reason.
