# ThreadClipperX (X Thread, no browser)

- ThreadClipperX reads public X (Twitter) posts, threads, photos and videos as text, for an AI agent or a person with a shell. It needs no account, no API key and no browser. Media is never retained: photos and video contact sheets exist only in a private temporary session, and only a text record remains.

- The core is a plain Python script (`bin/threadclipperx.py` in the repository; `x_thread.py` is a compatibility wrapper). This connector document and the matching skill are the operating wrapper for MeiMei and Muse; other agents can adapt the same script.

- Provenance: derived from `nyanshiba/muse-tan` `x_thread` (MIT), itself the Python port of the `x-thread` plugin from `nyanshiba/harness-bonsai` (commit 6e32b76). Audited, cut down (no direct-network mode, no browser fallback), and extended with video/caption textification.

- Raw page HTML stays inside the helper. Only the assembled digest or JSON reaches the conversation.

## Connect

- There is nothing to connect. The endpoints are public and the connector descriptor sets `require_auth` to false.

- Route history: the syndication endpoint (`cdn.syndication.twimg.com/tweet-result`) closed with HTTP 403 for all posts on 2026-12-19. Since v1.04.0 the primary route is the FxEmbed mirror (`api.fxtwitter.com`), with VxTwitter (`api.vxtwitter.com`) as a degraded fallback and syndication kept manual-only (`--route syndication`, never auto-tried). Mirrors are unofficial third-party dependencies: the post ID and the caller's IP address go to the mirror operator, and a route may stop without notice. Versions <= 1.03.1 no longer work; update by re-fetching from GitHub.
- Fixed host list: `api.fxtwitter.com`, `api.vxtwitter.com`, `cdn.syndication.twimg.com` (manual only), `x.com` (page), `pbs.twimg.com`, `video.twimg.com`, and `api.github.com` only for the rare update check (this tool's own repository; no post ID sent). Mirror-supplied media URLs are host-validated to `pbs.twimg.com` / `video.twimg.com` before fetching.

## Credentials

- This connector uses no credential. Do not ask the user for an X login, cookie or API key for it.

- Requests carry a `ThreadClipperX/<version>` user agent to mirrors/GitHub and a desktop browser user agent to X hosts. No account information is sent; on mirror routes the post ID and the machine's IP address reach the mirror operator (disclosed in output notes).

## Fetch a post or thread

- Run the helper with a status URL or a bare post ID. Thread mode is the default and builds the whole author thread.

```text
python3 ~/workspace/custom-connectors/custom.x_thread/bin/threadclipperx.py "https://x.com/<user>/status/<id>"
```

- Accepted inputs are `x.com` and `twitter.com` status URLs (including `/i/web/status/<id>`, `www.`, `mobile.`, `m.` and `/statuses/`), `fxtwitter.com` and `vxtwitter.com` mirror URLs, `publish.twitter.com` oembed URLs that wrap a status URL, and a bare numeric post ID.

- Transport is NAT-friendly, like the original. Requests are serialized and carried on one persistent keep-alive connection per host (one for the syndication host, one for x.com), through an explicit CONNECT tunnel when a proxy is configured. Measured 2026-11-10 by counting socket connect calls for a 5-post thread fetch: 24 connections with the previous per-request urllib transport, 3 with keep-alive (the designed pair plus one re-establishment). Thread and article outputs were byte-identical before and after the change.

- The digest starts with a header line `[x-thread] @<author> / <n> posts / root=<id> / start=<id>`, then the thread body numbered in order with t.co links already expanded. Quoted posts, other authors on the start path, and replies by others follow in their own marked sections. Post lines may carry a `· fav <n>` suffix: the post's favorite count at fetch time.

- Add `--json` when a later step needs fields instead of prose. The JSON carries `posts`, `ancestors`, `replies`, `quoted`, `excluded` and a `diagnostics` object with `chain_ok`, `start_included`, `notes_completed` and `tco_remaining`; each post object carries `favorite_count` when the payload provides one.

```text
python3 ~/workspace/custom-connectors/custom.x_thread/bin/threadclipperx.py "https://x.com/<user>/status/<id>" --json
```

- Add `--mode post` for a single post only, on the selected route.
- Route selection: `--route fx|vx|syndication` (default fx). Route switching is manual with a proposal: on a route-side failure of the fx route, the helper stops with exit code 5 and prints a proposal to consult the owner and re-run with `--route vx` (exact command included), unless `--allow-route-fallback` records the household's standing permission, in which case it retries via vx and discloses that in the notes/diagnostics. Post-side failures (404 etc.) never trigger a proposal. The vx route is degraded: no thread down-walk or reply list, counts may be stale from cache; degradation is disclosed in the output notes.
- Update check: only on route-side failure of the main (fx) route, and only once it has been failing for at least 14 days since the first recorded failure (small state file under the cache dir), then at most weekly. It queries this tool's own GitHub repository (releases/latest, falling back to tags), sends no post ID, and if a newer version exists prints a notice to consult the owner about updating. It never self-updates, and its own failures are silent.

```text
python3 ~/workspace/custom-connectors/custom.x_thread/bin/threadclipperx.py "https://x.com/<user>/status/<id>" --mode post
```

- Add `--media` to clip photos and videos into a private temporary session under `/tmp/threadclipperx-*`. Photos use small/medium/large by `--media-accuracy`, clamped to the original size with small fallback. For videos, captions are fetched first from the HLS playlist on `video.twimg.com` (caption track only; auto-generated tracks are labelled and may contain errors), so caption text is still returned when frame extraction is unavailable or fails. The video body uses an MP4 variant from the same host (10-minute and 20MB caps), is reduced to a timestamped contact sheet, and the MP4 plus individual frames are deleted inside the helper. `--media-accuracy 1|2|3` sets a frame-interval guide of 5s/2s/1s with at most 12/20/30 frames (evenly spaced on long videos, at least 6 frames for videos of 1 second or more) and splits contact sheets at 12 frames. Audio is not guessed or transcribed locally by default; output distinguishes no caption track from a failed caption fetch, and burned-in subtitles may be read from frames. With `--asr-command '<cmd>'` the operator can attach a local speech-recognition tool of their choice (no model bundled): for videos without a caption track, temporary 16 kHz mono audio is extracted, the command receives the WAV path as its last argument (or in place of a literal `{audio}` token) with stdin closed, and its stdout is printed as a `[transcript]` block labelled as possibly containing errors. The audio and any sidecar files are deleted afterwards; no audio stream or no speech is reported distinctly from a command failure. The command is chosen by the operator only, never from post content.

After reading every temporary image and writing the text record, always run the cleanup command named in the notes/JSON diagnostics, including after a failed reading:

```text
python3 ~/workspace/custom-connectors/custom.x_thread/bin/threadclipperx.py --cleanup /tmp/threadclipperx-...
```

Cleanup only accepts a marked ThreadClipperX session directly under the system temp directory, reports an error for a missing or unmarked directory, and verifies that it no longer exists. No X image, video, frame, or contact sheet is retained by design.

## What the build does

- On the fx route, the author's self-reply chain comes from `/2/thread/{id}` (works from a mid-thread start), replies by others from `/2/conversation/{id}?ranking_mode=recency`, and single posts from `/2/status/{id}`. Note-tweet text arrives already full-length with t.co expanded, so no page completion runs. Quotes arrive nested and are followed recursively.
- On the vx route, only single posts are fetched; parents are walked up one by one. There is no down-walk and no reply list.
- On the manual syndication route, the original walk applies: up via reply parents, then down via candidate IDs from the newest post's page, each verified through syndication. Note tweets get their full text back from the page HTML, with t.co links expanded from the page's embedded entity data. (The page HTML is currently shell-only without login, so page-dependent parts usually no-op.)

- Article posts get their full body rebuilt from the page's embedded content blocks, in order, with headings kept. A code block in the article, such as a copy-and-paste prompt, is spliced in at the last embedded-media position when there is exactly one, and appended at the end when there are several. This article handling is an addition of this port and was not in the original plugin.

- Quoted posts are followed until no new quote appears (nested on mirror routes; re-fetched on the syndication route).

- Set `X_THREAD_DEBUG=1` to append diagnostics to `/tmp/x-thread.log` and the rendered digest to `/tmp/x-thread-render.txt`. The paths can be changed with `X_THREAD_LOG` and `X_THREAD_RENDER`.

## Recover from errors

- Exit code 2 means the target was not a status URL or post ID. Fix the input instead of retrying.

- Exit code 3 means a post-side failure (deleted, protected, age-gated, empty, or tombstone). Exit code 4 means a route-side failure (transport, timeout, HTTP 429/5xx, or unexpected payload). Exit code 5 means a route-switch proposal: the fx route failed route-side and no standing fallback permission was given; relay the proposal to the owner and re-run only with their agreement. stderr carries `reason_category=post|route`. Report `Could not fetch this post: <reason>.` with that category and stop (local rule, 2026-12-03): no browser fallback for X, no retry loop.

- A degraded build flags itself: the digest ends with `[x-thread] notes:` lines naming the route used, any fallback/degradation, and what may be missing; `--json` carries the same signals as `diagnostics.route`, `diagnostics.route_notes`, `diagnostics.update_notice`, `diagnostics.start_page_ok` and `diagnostics.uncompleted_longform`.

- Keep request volume modest. Calls run one at a time in order, and a single thread build is the intended unit of work. Do not bulk crawl timelines or poll with this helper. Never auto-try the syndication route; it returned 403 and must not be hammered.

## Direct-network mode — removed

ThreadClipperX has no direct-network mode and no dormant direct-network branches. The upstream `directnet.py`/`zone.hosts` were never installed, and on 2026-12-17 the remaining unreachable branches were deleted. Do not propose or attempt a direct-network route. All fetches use the environment's normal HTTPS route (CONNECT tunnel when a proxy is configured).

## Limits

- Replies are limited to what the route exposes without a login. Some replies stay hidden and the count in the digest is a floor, not a total.

- The down walk stops after 12 hops and the up walk after 500 posts, matching the original.

- Note completion covers the thread body and the start post in ancestors. Notes quoted by the thread, and notes in replies, stay truncated, matching the original.

- Media clipping is opt-in (`--media`), temporary, and must end with verified `--cleanup`. Videos/GIFs become contact sheets; MP4s and frames are deleted by the helper. Caption tracks, when present in the HLS playlist on video.twimg.com, are returned as timestamped text (auto-generated tracks are labelled as such and may contain errors); otherwise speech is reported untranscribed unless burned-in subtitles can be read. Caption files are never saved.

- Verification status: v1.04.2 route-closure classification and update-check date constant (offline tests, 32 total); v1.04.1 Article body extraction (content.blocks + entityMap) and v1.04.0 mirror routes were run live on 2026-12-19 (thread, mid-thread start, long note, Article full text, video media with verified cleanup, 404 post-side, vx degraded read). Earlier syndication-era verification covered article/note completion, reply separation, JSON output, mirror URLs, and HLS caption extraction. Offline tests in `tests/` cover caption track choice, VTT parsing, host guards, cleanup boundaries, mirror payload mapping, route proposal/fallback, and update-check timing.