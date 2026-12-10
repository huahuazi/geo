"""调用概览的回归测试：跨 samples / publish.json 聚合的口径。"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import calls
import geolib as G


class CallsCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._work = G.WORK
        G.WORK = Path(self._td.name)
        self.slug = "t1"
        pdir = G.WORK / self.slug
        (pdir / "samples").mkdir(parents=True)
        G.write_json(pdir / "geo.json", {"slug": self.slug, "brand": {"name": "甲"},
                                         "market": "cn"})
        G.write_jsonl(pdir / "samples" / "2026-12-08.jsonl", [
            {"platform": "glm", "ok": True, "elapsed_ms": 1000, "search_enabled": False},
            {"platform": "glm", "ok": False, "error": "HTTP 400: bad", "elapsed_ms": 200},
            {"platform": "kimi", "ok": True, "elapsed_ms": 3000, "search_enabled": True},
        ])
        G.write_json(pdir / "publish.json", [
            {"platform": "zhihu", "status": "published"},
            {"platform": "zhihu", "status": "draft"},
            {"platform": "toutiao", "status": "exported"},
        ])

    def tearDown(self):
        G.WORK = self._work
        self._td.cleanup()

    def test_engine_aggregation(self):
        r = calls.run(self.slug)
        self.assertTrue(r["ok"])
        self.assertEqual(r["sample_calls"], 3)
        self.assertEqual(r["sample_ok"], 2)
        self.assertEqual(r["sample_fail"], 1)
        by = {e["code"]: e for e in r["engines"]}
        self.assertEqual(by["glm"]["calls"], 2)
        self.assertEqual(by["glm"]["ok"], 1)
        self.assertEqual(by["glm"]["top_errors"][0]["n"], 1)
        self.assertEqual(by["kimi"]["search"], 1)

    def test_channel_states(self):
        r = calls.run(self.slug)
        ch = {c["code"]: c for c in r["channels"]}
        self.assertEqual(ch["zhihu"]["calls"], 2)
        self.assertEqual(ch["zhihu"]["states"]["published"], 1)
        self.assertEqual(ch["zhihu"]["states"]["draft"], 1)
        self.assertEqual(ch["toutiao"]["states"]["exported"], 1)

    def test_no_samples(self):
        r = calls.run("nope")
        self.assertFalse(r["ok"])


if __name__ == "__main__":
    unittest.main()
