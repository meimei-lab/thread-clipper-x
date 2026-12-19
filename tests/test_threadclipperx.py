import importlib.util, os, sys, tempfile, unittest
BIN = os.path.join(os.path.dirname(__file__), "..", "bin", "threadclipperx.py")
spec = importlib.util.spec_from_file_location("threadclipperx", BIN)
tcx = importlib.util.module_from_spec(spec); spec.loader.exec_module(tcx)

class TestCaptions(unittest.TestCase):
    def test_choose_track_prefers_ja_and_rejects_other_host(self):
        master = ('#EXT-X-MEDIA:TYPE=SUBTITLES,NAME="en (auto-generated)",URI="/pl/en.m3u8",LANGUAGE="en",CHARACTERISTICS="twitter.auto-generated"\n'
                  '#EXT-X-MEDIA:TYPE=SUBTITLES,NAME="ja",URI="/pl/ja.m3u8",LANGUAGE="ja"\n'
                  '#EXT-X-MEDIA:TYPE=SUBTITLES,NAME="evil",URI="https://example.com/x.m3u8",LANGUAGE="ja"\n')
        t = tcx._choose_caption_track(master, "https://video.twimg.com/pl/master.m3u8")
        self.assertEqual(t["language"], "ja"); self.assertFalse(t["auto_generated"])
    def test_no_track(self):
        self.assertIsNone(tcx._choose_caption_track("#EXTM3U\n", "https://video.twimg.com/pl/m.m3u8"))
    def test_vtt_tags_and_rolling_dedupe(self):
        vtt = ("WEBVTT\n\n00:00:00.000 --> 00:00:02.000\n<X-word-ms 0>Hello\n\n"
               "00:00:01.000 --> 00:00:03.000\nHello world\n\n"
               "00:00:04.000 --> 00:00:05.000\nNext line\n")
        cues = tcx._parse_vtt(vtt)
        self.assertEqual([c["text"] for c in cues], ["Hello world", "Next line"])
    def test_caption_host_guard(self):
        with self.assertRaises(ValueError):
            tcx._video_get_text("https://example.com/x.vtt", 1000)

class TestCleanup(unittest.TestCase):
    def test_rejects_outside_temp(self):
        with self.assertRaises(ValueError):
            tcx.cleanup_session(os.path.expanduser("~"))
    def test_rejects_symlink(self):
        d = tempfile.mkdtemp(prefix="threadclipperx-")
        link = d + "-link"; os.symlink(d, link)
        try:
            with self.assertRaises(ValueError): tcx.cleanup_session(link)
        finally:
            os.unlink(link); os.rmdir(d)

class TestMediaOf(unittest.TestCase):
    def test_hls_kept_only_for_captions_mp4_for_body(self):
        j = {"mediaDetails": [{"type": "video", "original_info": {"width": 1280, "height": 720},
             "video_info": {"duration_millis": 1000, "variants": [
                 {"content_type": "application/x-mpegURL", "url": "https://video.twimg.com/pl/m.m3u8"},
                 {"content_type": "video/mp4", "url": "https://video.twimg.com/vid/1280x720/a.mp4", "bitrate": 1000},
                 {"content_type": "video/mp4", "url": "https://example.com/vid/1280x720/a.mp4", "bitrate": 1000}]}}]}
        m = tcx.media_of(j)[0]
        self.assertTrue(m["hls_url"].endswith("m.m3u8"))
        self.assertEqual(len(m["variants"]), 1)

class WordingTest(unittest.TestCase):
    def test_captions_only_reason(self):
        line = tcx._media_line({"type": "captions", "reason": "video contact sheet skipped (run cap); captions only",
                                "captions": {"status": "none"}})
        self.assertIn("run cap", line)
        self.assertIn("no caption track", line)

    def test_cleanup_missing_is_plain_error(self):
        with self.assertRaises(ValueError):
            tcx.cleanup_session("/tmp/threadclipperx-definitely-missing-xyz")


class CarbonFinalTest(unittest.TestCase):
    def test_distant_repeat_kept(self):
        vtt = ("WEBVTT\n\n00:00:02.000 --> 00:00:05.000\nThank you for watching\n\n"
               "00:01:30.000 --> 00:01:32.000\nThank you\n")
        self.assertEqual(len(tcx._parse_vtt(vtt)), 2)

    def test_note_body_kept(self):
        vtt = "WEBVTT\n\n00:00:01.000 --> 00:00:04.000\nNOTE: this applies to v2\n"
        self.assertEqual(tcx._parse_vtt(vtt)[0]["text"], "NOTE: this applies to v2")

    def test_limit_plus_one(self):
        vtt = "WEBVTT\n\n" + "\n\n".join(
            f"00:{i//60:02d}:{i%60:02d}.000 --> 00:{i//60:02d}:{i%60:02d}.500\nline {i}" for i in range(450))
        self.assertEqual(len(tcx._parse_vtt(vtt, limit=401)), 401)

    def test_cleanup_empty_rejected(self):
        with self.assertRaises(ValueError):
            tcx.cleanup_session("")


class AsrHookTest(unittest.TestCase):
    def test_transcript_line(self):
        line = tcx._media_line({"type": "video", "duration_seconds": 10, "width": 640, "height": 360,
                                "path": "/tmp/x.jpg", "frame_times": [1.0], "audio_status": "local ASR transcript below",
                                "transcript": {"status": "ok", "text": "hello world"}})
        self.assertIn("[transcript] local ASR command (may contain errors)", line)
        self.assertIn("hello world", line)

    def test_asr_command_unset_by_default(self):
        self.assertIsNone(tcx.ASR_COMMAND)

    def _make_mp4(self, session, with_audio=True):
        import subprocess
        mp4 = os.path.join(session, "in.mp4")
        args = ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi",
                "-i", "color=black:s=64x64:d=1:r=5"]
        if with_audio:
            args += ["-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                     "-shortest"]
        args += ["-y", mp4]
        subprocess.run(args, check=True)
        return mp4

    def test_run_asr_dummy_command_and_sidecar_cleanup(self):
        import shutil
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg required")
        with tempfile.TemporaryDirectory() as session:
            mp4 = self._make_mp4(session)
            old = tcx.ASR_COMMAND
            tcx.ASR_COMMAND = ("python3 -c \"import sys,os; "
                               "open(sys.argv[1]+'.txt','w').write('x'); "
                               "print('hello asr')\"")
            try:
                res = tcx._run_asr(mp4, session)
            finally:
                tcx.ASR_COMMAND = old
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["text"], "hello asr")
            # WAV と副産物 .txt が残っていない
            self.assertEqual(os.listdir(session), ["in.mp4"])

    def test_run_asr_no_audio_stream_is_none(self):
        import shutil
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg required")
        with tempfile.TemporaryDirectory() as session:
            mp4 = self._make_mp4(session, with_audio=False)
            old = tcx.ASR_COMMAND
            tcx.ASR_COMMAND = "python3 -c \"print('should not run')\""
            try:
                res = tcx._run_asr(mp4, session)
            finally:
                tcx.ASR_COMMAND = old
            self.assertEqual(res["status"], "none")

    def test_run_asr_empty_output_is_none(self):
        import shutil
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg required")
        with tempfile.TemporaryDirectory() as session:
            mp4 = self._make_mp4(session)
            old = tcx.ASR_COMMAND
            tcx.ASR_COMMAND = "python3 -c \"pass\""
            try:
                res = tcx._run_asr(mp4, session)
            finally:
                tcx.ASR_COMMAND = old
            self.assertEqual(res["status"], "none")


if __name__ == "__main__":
    unittest.main()



class MirrorMappingTest(unittest.TestCase):
    def test_fx_mapping_media_host_validation_and_parent(self):
        s = {"id": "2000000000000000002", "text": "hello", "likes": 5,
             "created_at": "Fri Dec 18 13:28:59 +0000 2026",
             "author": {"screen_name": "someone"},
             "replying_to": {"screen_name": "someone",
                             "status": "2000000000000000001"},
             "is_note_tweet": True,
             "media": {"all": [
                 {"type": "photo", "url": "https://example.com/x.jpg",
                  "width": 10, "height": 10},
                 {"type": "video", "duration": 12, "width": 1280,
                  "height": 720,
                  "thumbnail_url": "https://pbs.twimg.com/t.jpg",
                  "formats": [
                      {"container": "m3u8",
                       "url": "https://video.twimg.com/pl/m.m3u8"},
                      {"container": "mp4", "bitrate": 1000,
                       "url": "https://video.twimg.com/vid/1280x720/a.mp4"},
                      {"container": "mp4", "bitrate": 2000,
                       "url": "https://example.com/vid/1280x720/a.mp4"}]}]}}
        p = tcx.fx_to_tweet(s)
        self.assertEqual(p["parent"], "2000000000000000001")
        self.assertEqual(p["full_text"], "hello")
        self.assertEqual(len(p["media"]), 1)
        self.assertEqual(p["media"][0]["duration_millis"], 12000)
        self.assertTrue(p["media"][0]["hls_url"].endswith("m.m3u8"))
        self.assertEqual(len(p["media"][0]["variants"]), 1)

    def test_article_content_blocks_and_entity_map(self):
        article = {"title": "My Article", "preview_text": "Intro para.",
                   "content": {
                       "blocks": [
                           {"type": "unstyled", "text": "Intro para."},
                           {"type": "header-two", "text": "Section"},
                           {"type": "unordered-list-item", "text": "one"},
                           {"type": "unordered-list-item", "text": "two"},
                           {"type": "ordered-list-item", "text": "first"},
                           {"type": "blockquote", "text": "quoted line"},
                           {"type": "atomic", "text": " ",
                            "entityRanges": [{"key": 0, "offset": 0,
                                              "length": 1}]},
                           {"type": "atomic", "text": " ",
                            "entityRanges": [{"key": 1, "offset": 0,
                                              "length": 1}]},
                           {"type": "unstyled", "text": "Closing."}],
                       "entityMap": {
                           "0": {"type": "MEDIA", "data": {}},
                           "1": {"type": "CODE",
                                 "data": {"code": "print('hi')",
                                          "language": "python"}}}}}
        title, preview, body = tcx._article_fields(article)
        self.assertEqual(title, "My Article")
        self.assertIn("# My Article", body)
        self.assertIn("Intro para.", body)
        self.assertIn("## Section", body)
        self.assertIn("- one\n- two", body)
        self.assertIn("1. first", body)
        self.assertIn("> quoted line", body)
        self.assertIn("[media]", body)
        self.assertIn("```python\nprint('hi')\n```", body)
        self.assertTrue(body.rstrip().endswith("Closing."))

    def test_vx_mapping_degraded_fields(self):
        d = {"tweetID": "2000000000000000003", "text": "hi",
             "user_screen_name": "someone", "likes": 1,
             "date": "Fri Dec 18 13:28:59 +0000 2026",
             "replyingToID": "2000000000000000001",
             "media_extended": [
                 {"type": "image", "url": "https://example.com/x.jpg",
                  "size": {"width": 1, "height": 1}},
                 {"type": "video",
                  "url": "https://video.twimg.com/vid/a.mp4",
                  "duration_millis": 3000,
                  "size": {"width": 640, "height": 360}}]}
        p = tcx.vx_to_tweet(d)
        self.assertEqual(p["parent"], "2000000000000000001")
        self.assertEqual(len(p["media"]), 1)
        self.assertEqual(p["media"][0]["type"], "video")


class RouteProposalTest(unittest.TestCase):
    def _run_main(self, argv):
        import contextlib, io
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tcx.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_fx_route_failure_proposes_vx_exit5(self):
        orig_fx, orig_note = tcx.fx_fetch, tcx.note_main_route_failure
        tcx.fx_fetch = lambda path: (None, "route", 503)
        tcx.note_main_route_failure = lambda *a, **k: None
        try:
            code, _out, err = self._run_main(
                ["https://x.com/someone/status/2000000000000000001"])
        finally:
            tcx.fx_fetch, tcx.note_main_route_failure = orig_fx, orig_note
        self.assertEqual(code, 5)
        self.assertIn("route-switch proposal", err)
        self.assertIn("--route vx", err)
        self.assertIn("Consult the owner", err)

    def test_allow_fallback_retries_vx_and_discloses(self):
        orig_fx, orig_vx = tcx.fx_fetch, tcx.vx_fetch
        orig_note = tcx.note_main_route_failure
        tcx.fx_fetch = lambda path: (None, "route", 503)
        tcx.note_main_route_failure = lambda *a, **k: None
        tcx.vx_fetch = lambda pid: ({
            "tweetID": pid, "text": "via vx", "user_screen_name": "someone",
            "likes": 1, "date": "Fri Dec 18 13:28:59 +0000 2026",
            "replyingToID": None, "media_extended": []}, None, 200)
        try:
            code, out, _err = self._run_main(
                ["--allow-route-fallback",
                 "https://x.com/someone/status/2000000000000000001"])
        finally:
            tcx.fx_fetch, tcx.vx_fetch = orig_fx, orig_vx
            tcx.note_main_route_failure = orig_note
        self.assertEqual(code, 0)
        self.assertIn("via vx", out)
        self.assertIn("VxTwitter fallback", out)

    def test_post_side_failure_no_proposal(self):
        orig_fx = tcx.fx_fetch
        tcx.fx_fetch = lambda path: (None, "post", 404)
        try:
            code, _out, err = self._run_main(
                ["https://x.com/someone/status/2000000000000000001"])
        finally:
            tcx.fx_fetch = orig_fx
        self.assertEqual(code, 3)
        self.assertNotIn("proposal", err)


class UpdateCheckTest(unittest.TestCase):
    def test_timing_14d_then_weekly(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            day = 86400
            fetch = lambda: "v9.99.9"
            self.assertIsNone(tcx.note_main_route_failure(
                now=0, state_path=path, fetch_latest=fetch))
            self.assertIsNone(tcx.note_main_route_failure(
                now=13 * day, state_path=path, fetch_latest=fetch))
            notice = tcx.note_main_route_failure(
                now=14 * day, state_path=path, fetch_latest=fetch)
            self.assertIn("v9.99.9", notice)
            self.assertIn("Consult", notice)
            self.assertIsNone(tcx.note_main_route_failure(
                now=20 * day, state_path=path, fetch_latest=fetch))
            self.assertIsNotNone(tcx.note_main_route_failure(
                now=21 * day, state_path=path, fetch_latest=fetch))

    def test_no_newer_version_silent_and_success_resets(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            tcx.note_main_route_failure(now=0, state_path=path,
                                        fetch_latest=lambda: "v1.04.2")
            self.assertIsNone(tcx.note_main_route_failure(
                now=30 * 86400, state_path=path,
                fetch_latest=lambda: "v1.04.2"))
            tcx.note_main_route_success(state_path=path)
            state = tcx._load_state(path)
            self.assertNotIn("first_main_route_failure", state)


class RouteClosureClassificationTest(unittest.TestCase):
    class _Client:
        def __init__(self, status, body):
            self.status, self.body = status, body
        def get(self, path, headers=None, max_bytes=None):
            return self.status, {}, self.body

    def test_blanket_403_is_route_side(self):
        for body in (b'{"error": "Forbidden."}', b"<html>challenge</html>"):
            _d, cat, _s = tcx._mirror_get(self._Client(403, body), "/2/status/1")
            self.assertEqual(cat, "route")

    def test_envelope_403_is_post_side(self):
        body = b'{"code": 403, "message": "This account is protected"}'
        _d, cat, _s = tcx._mirror_get(self._Client(403, body), "/2/status/1")
        self.assertEqual(cat, "post")

    def test_404_stays_post_side(self):
        _d, cat, _s = tcx._mirror_get(self._Client(404, b"<html>"), "/x")
        self.assertEqual(cat, "post")

    def test_parse_version_constant(self):
        self.assertEqual(
            tcx._parse_version_constant('VERSION = "9.08.7"\n'), "9.08.7")
        self.assertIsNone(tcx._parse_version_constant("nothing"))


class LastUpdatedUpdateCheckTest(unittest.TestCase):
    def test_stale_copy_checks_on_first_failure_then_weekly(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            updated = tcx._last_updated_epoch("2026-12-19")
            now = updated + 14 * 86400
            notice = tcx.note_main_route_failure(
                now=now, state_path=path, fetch_latest=lambda: "v9.99.9",
                last_updated="2026-12-19")
            self.assertIn("v9.99.9", notice)
            self.assertIsNone(tcx.note_main_route_failure(
                now=now + 86400, state_path=path,
                fetch_latest=lambda: "v9.99.9", last_updated="2026-12-19"))

    def test_fresh_copy_waits(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            updated = tcx._last_updated_epoch("2026-12-19")
            self.assertIsNone(tcx.note_main_route_failure(
                now=updated + 86400, state_path=path,
                fetch_latest=lambda: "v9.99.9", last_updated="2026-12-19"))
