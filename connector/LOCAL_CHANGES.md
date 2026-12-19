# Local changes from upstream (this household)

- Source: github.com/nyanshiba/muse-tan @ d933b691d4555c32b594f914236bef70e7cd9c0e (MIT)
- Installed: 2026-12-03, after a full static audit of all code by Muse and one live --mode post test.
- Installed scope: only `custom.x_thread` and `x_post_fetch`. Upstream AGENTS.md and all other skills/connectors were NOT imported.

## Diffs from upstream

1. `bin/directnet.py` and `bin/zone.hosts`: not installed (direct-network removal, Plan B).
2. `bin/x_thread.py`: only two removals — (a) the `--direct-network` add_argument block, (b) the `if args.direct_network:` lines in main(). Everything else byte-identical to upstream (pre-edit MD5 615fbe927b57ac8d17c6bf0e6cf919f2). DIRECT_NETWORK stays False permanently; its internal branches are unreachable. py_compile verified after edit.
3. `CONNECTOR.md`: the upstream direct-network measured-notes section was replaced with a short "NOT INSTALLED" note; the exit-code-3 recovery line and the --media direct clause were aligned to the local rule.
4. `README.md`: the --direct-network bullet now notes the local removal.
5. `../..//custom-skills/x_post_fetch/SKILL.md`: upstream browser fallback replaced with the local rule — on failure report `Could not fetch this post: <reason>.` + reason category and stop; no browser fallback for X, no direct-network proposal.

## Rationale (user decision, 2026-12-03)

Direct-network would require flipping the global Direct network protocols > "other TCP connections" setting from Deny to Ask (category-wide, not per-host/per-connector), for zero benefit since the proxy route works. If the proxy route ever dies, an X-only hardened direct variant (3 pinned hosts, port 443 only, DoH removed) is the reserved redesign.

## ThreadClipperX v1.00.0 (2026-12-17)

- Renamed the publishable derivative ThreadClipperX; upstream MIT attribution retained in README/LICENSE.
- Deleted all remaining dormant direct-network branches; no direct-network code remains.
- `--media` no longer retains photos. Photos and video contact sheets live only in a private temporary session and require verified `--cleanup`.
- Added video/GIF clipping: fixed `video.twimg.com` MP4 only, HLS excluded, duration/size caps, timestamped contact sheet, MP4/frames deleted inside the helper, audio reported untranscribed when no caption track is present.
- Added `--media-accuracy 1|2|3` for one-step acquisition improvement after a correction.
- `bin/x_thread.py` is now only a compatibility wrapper; `bin/threadclipperx.py` is the implementation.

## ThreadClipperX v1.00.1 (2026-12-17)

- Carbon audit set 1: bounded HTTP response reads, proxy credential decoding, same-host redirect resolution, quoted-video retention, author replies to readers, post/route exit-code separation, media prechecks, empty-session removal, signal cleanup, and marked stale-session GC.

## ThreadClipperX v1.01.0 (2026-12-17)

- Carbon audit sets 2+3: removed the 15-second down-walk sleep (one page fetch, one refresh only when the post rest_id marker is absent, failures cached), min-known candidate floor, GIF duration measurement via ffmpeg, accuracy-linked frame interval/photo variant, 12-frame contact-sheet splitting with long-edge-minimising columns, i/web/status URLs, 15-20 digit IDs, raw-HTML-first long-form extraction, and note matching guards.

## ThreadClipperX v1.01.1 (2026-12-17)

- Carbon re-audit fixes: merged raw/unescaped long-form extraction (no short-circuit), quoted Article title/preview, signal-safe session cleanup, start-page marker check, GIF probe encoding/deadline and first-frame fallback, sheet layout/numbering, photo oversize fallback, JSON media_notes, wrapper import exports, and doc sync.

## ThreadClipperX v1.01.2 (2026-12-18)

- Carbon third-round fixes: single-encoded JSON neutralisation before unescape merge, wrapper module identity, quoted-quote Article fields, note guard removal, main state reset ordering, atomic-only content_state skip, cleanup trailing-slash symlink check, and doc wording.

## ThreadClipperX v1.01.3 (2026-12-18)

- Carbon fourth-round fix: note candidate length measured after stripping trailing ellipsis/t.co on both sides, staged by mention handling, so truncated text no longer self-matches.

- v1.02.0 (2026-12-18): HLS caption-track extraction (text only, auto-generated labelled, host/size/cue caps), offline tests, byline changed to MeiMei, failure wording neutralised, verification log post IDs withheld, README accuracy/role wording corrected, missing-dependency distinction, minimum 6 frames for short videos.
- v1.02.1 (2026-12-18): copyright line is MeiMei only (orthodox form); co-creation credit moved to README/docstring.
- v1.02.2 (2026-12-18): Grok review fixes — captions fetched first and returned even when frame extraction/dependencies fail, caption fetch failure distinguished from no track, 400-cue truncation reported, caption heading de-duplicated, minimum 6 frames from 1 second, cleanup requires the session marker and errors on missing sessions, CONNECTOR.md opening reordered for first-time readers and stale media paragraph rewritten, provenance naming unified.
- v1.02.3 (2026-12-18): Grok re-review wording fixes — captions-only entries state why the sheet was skipped (dependency/run cap/failure), run-cap note no longer claims later media was not fetched, cleanup deletion failures report as a plain error, exactly-400-cue captions are not marked truncated.
- v1.02.4 (2026-12-18): fix run-cap reason wording copy-paste error and move WordingTest before unittest.main() (Grok final check).
- v1.02.5 (2026-12-18): Carbon final-audit fixes — caption fetching now counts toward the media run cap, 400-cue truncation judged by an actual 401st cue, VTT rolling-merge limited to adjacent cues and NOTE-style body text kept, empty WebVTT is none not error, partial cues kept on oversize segment, https/language-subtag handling, reason wording de-duplicated, cleanup empty/uid guards, quoted caption indentation.


## v1.03.0 (2026-12-18)

- Optional `--asr-command` hook: for videos without an X caption
  track, extract temporary 16 kHz mono audio and run the operator's
  local speech-recognition command (WAV path as last argument or via
  `{audio}`), printing its stdout as a labelled transcript. No model
  bundled; audio deleted afterwards; command never taken from post
  content. Prompted by an early user's Muse attaching a Japanese ASR
  model (Haas-ja) to its copy.
- v1.03.1 (2026-12-18): Carbon audit fixes for the ASR hook — frame deadline separated from ASR runtime, silent/no-speech distinguished from command failure, stdin blocked and side files cleaned up, docs/tests synced (18 tests).
- v1.04.0 (2026-12-19): mirror-route redesign after syndication closed with HTTP 403. FxEmbed primary (/2/thread, /2/conversation, /2/status), VxTwitter degraded fallback, syndication manual-only (--route syndication, never auto-tried). Manual route switching with proposal (exit 5) unless --allow-route-fallback records household standing permission. Update check only after the main route has failed route-side for >=14 days, then weekly, against this tool's own GitHub repo (releases/latest, tags fallback), no post ID sent, never self-updates. Mirror media URLs host-validated; route/fallback/degradation disclosed in notes and JSON diagnostics. 25 tests.
- v1.04.1 (2026-12-19): Article body extraction fixed for the mirror route. FxEmbed v2 carries the Draft.js document at article.content.blocks with content.entityMap; _article_fields now renders headings, lists, blockquotes, code blocks, and atomic media/code entities (previously title+preview only). 26 tests.
- v1.04.2 (2026-12-19): Grok audit fixes. Mirror 401/403 now classify post-side only with the mirror's own JSON error envelope; a blanket 403 (route closure) classifies route-side so the exit-5 proposal, fallback, and update check still fire. LAST_UPDATED date constant beside VERSION (internal only): a copy 14+ days past its own last-updated date may run the update check on route-side failure even if its first-failure record is recent; state file still rate-limits weekly. Update check falls back to the VERSION constant on main when no release/tag exists for the newest version. README discloses the cache state file (timestamps only) and the User-Agent tool name/version sent to mirrors; origin note records the 2026-12-19 divergence from upstream. 32 tests.
