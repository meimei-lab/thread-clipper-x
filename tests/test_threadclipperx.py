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


if __name__ == "__main__":
    unittest.main()

