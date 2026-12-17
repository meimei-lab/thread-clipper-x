# ThreadClipperX (X Thread, no browser)

- `custom.x_thread` reads public X (Twitter) posts through two unauthenticated HTTPS endpoints, the syndication tweet result and the public status page HTML. It needs no account, no API key and no browser.

- The helper is `~/workspace/custom-connectors/custom.x_thread/bin/threadclipperx.py` (`x_thread.py` is a compatibility wrapper), derived from the Python port of the user's own OpenCode plugin `x-thread` from `nyanshiba/harness-bonsai` (`.config/opencode/plugins/x-thread/`, commit 6e32b76, MIT). Its text digest format matches the original.

- Raw page HTML stays inside the helper. Only the assembled digest or JSON reaches the conversation.

## Connect

- There is nothing to connect. The endpoints are public and the connector descriptor sets `require_auth` to false.

- The syndication endpoint is unofficial and undocumented. X can change or retire it without notice, so treat a sudden failure as an upstream change before suspecting local setup.

## Credentials

- This connector uses no credential. Do not ask the user for an X login, cookie or API key for it.

- Requests carry only a desktop browser user agent string. Nothing about the user is sent.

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

- Add `--mode post` for a single post only. It makes one syndication request, never fetches the page, and warns when the post is long form because the text may be truncated in this mode.

```text
python3 ~/workspace/custom-connectors/custom.x_thread/bin/threadclipperx.py "https://x.com/<user>/status/<id>" --mode post
```

- Add `--media` to clip photos and videos into a private temporary session under `/tmp/threadclipperx-*`. Photos use small/medium/large by `--media-accuracy`, clamped to the original size with small fallback. Videos/GIFs use an MP4 variant from `video.twimg.com` only (HLS excluded, 10-minute and 20MB caps), are reduced to a timestamped contact sheet, and the MP4 plus individual frames are deleted inside the helper. `--media-accuracy 1|2|3` sets frame interval to 5s/2s/1s and splits contact sheets at 12 frames. Audio is not guessed or transcribed locally; output states when it is untranscribed and burned-in subtitles may be read from frames.

After reading every temporary image and writing the text record, always run the cleanup command named in the notes/JSON diagnostics, including after a failed reading:

```text
python3 ~/workspace/custom-connectors/custom.x_thread/bin/threadclipperx.py --cleanup /tmp/threadclipperx-...
```

Cleanup only accepts a ThreadClipperX session directly under the system temp directory and verifies that it no longer exists. No X image, video, frame, or contact sheet is retained by design.

## What the build does

- The walk goes up first, following reply parents in the syndication payload until the root, so starting from any post in a thread returns the whole thread.

- The walk then goes down. Candidate IDs are read from the newest post's page and each candidate is verified through syndication, so only the author's own self-reply chain joins the body and other people's replies land in the replies section.

- Note tweets get their full text back from the page HTML, with t.co links expanded from the page's embedded entity data.

- Article posts get their full body rebuilt from the page's embedded content blocks, in order, with headings kept. A code block in the article, such as a copy-and-paste prompt, is spliced in at the last embedded-media position when there is exactly one, and appended at the end when there are several. This article handling is an addition of this port and was not in the original plugin.

- Quoted posts are re-fetched through syndication and followed until no new quote appears.

- Set `X_THREAD_DEBUG=1` to append diagnostics to `/tmp/x-thread.log` and the rendered digest to `/tmp/x-thread-render.txt`. The paths can be changed with `X_THREAD_LOG` and `X_THREAD_RENDER`.

## Recover from errors

- Exit code 2 means the target was not a status URL or post ID. Fix the input instead of retrying.

- Exit code 3 means a post-side failure (deleted, protected, age-gated, empty, or tombstone). Exit code 4 means a route-side failure (transport, timeout, HTTP 429/5xx, or unexpected payload). stderr carries `reason_category=post|route`. Report 「muse-tanじゃだめだった」 with that category and stop (local rule, 2026-12-03): no browser fallback for X, no retry loop.

- An empty or short page result only disables the page-dependent parts. The thread body from syndication is still returned, so a digest with no down-chain and no note completion usually means the page fetch failed, not that the thread has no continuation. The digest flags this itself: a degraded build ends with `[x-thread] notes:` lines naming what may be missing, and `--json` carries the same signals as `diagnostics.start_page_ok` and `diagnostics.uncompleted_longform`.

- Keep request volume modest. Syndication calls run one at a time in order, and a single thread build is the intended unit of work. Do not bulk crawl timelines or poll with this helper.

## Direct-network mode — removed

ThreadClipperX has no direct-network mode and no dormant direct-network branches. The upstream `directnet.py`/`zone.hosts` were never installed, and on 2026-12-17 the remaining unreachable branches were deleted. Do not propose or attempt a direct-network route. All fetches use the environment's normal HTTPS route (CONNECT tunnel when a proxy is configured).

## Limits

- Replies are limited to what the public conversation page exposes without a login. Some replies stay hidden and the count in the digest is a floor, not a total.

- The down walk stops after 12 hops and the up walk after 500 posts, matching the original.

- Note completion covers the thread body and the start post in ancestors. Notes quoted by the thread, and notes in replies, stay truncated, matching the original.

- Media clipping is opt-in (`--media`), temporary, and must end with verified `--cleanup`. Videos/GIFs become contact sheets; MP4s and frames are deleted by the helper. Captions are not present in the current syndication payload, so speech is reported untranscribed unless burned-in subtitles can be read.

- Verification status, checked 2026-11-05 and updated 2026-11-08. Single post reads, the article build with its code block, reply separation, starting from a reply, JSON output and mirror URLs were all run live against real posts. The self-chain adoption in the down walk was covered by unit tests only until 2026-11-08, when it was verified live against a real long self-thread: @shibanyan_1's 5-post self-thread (root 2082663972772479395, posted 2026-07-30 to 2026-08-04). Runs starting from the root and from the last post returned the identical 5 posts in order, every post's parent matched the previous post, and diagnostics reported chain_ok and start_included true with tco_remaining 0; no self-reply was left in the replies section. Long-form completion was also run live on @hwchase17's "Your harness, your memory" (2042978500567609738, first fetched 2026-11-06 and re-run 2026-11-08): the full 9,137 characters were returned with note_completed true; in the helper's classification that post is article-type (is_article). The note_tweet-specific branch was then also verified live on 2026-11-08 against @Nikinik58681513's note post (2118596647467020576, is_note true, is_article false): syndication alone returned 206 truncated characters, thread mode completed the full 1,215 characters with note_completed true and tco_remaining 0. ThreadClipperX v1.00.1 safety fixes were verified live on 2026-12-17 against the same video post and synthetic failure cases. ThreadClipperX v1.00.0 media clipping was verified live on 2026-12-17 against a 106.1-second video post: 1034x360 MP4 selected, 12 timestamped frames composed into a legible contact sheet, only the sheet remained in the temporary session, and `--cleanup` verified the session was gone. Favorite counts were verified live on 2026-11-19: the digest with the counts stripped is byte-identical to the pre-change baseline on the standing 5-post thread; body, start-path and quoted posts (including a quote of a quote) carry the count in both the digest and `--json`, reply entries carry it in neither, and a genuine zero prints as `fav 0` while a missing value prints nothing.

- Deleted, protected or age-gated posts cannot be read this way.

## Related skills

- [Read X Posts and Threads](../../custom-skills/x_post_fetch/SKILL.md)

- Use `muse.skill_search` to find other skills and `muse.connector_search` to find other connectors.
