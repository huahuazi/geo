"""逐题位次序列的回归测试：跨期、断点、delta。"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import analytics
import geolib as G


def row(qid, cands, date=None):
    return {
        "question_id": qid, "platform": "glm", "platform_name": "GLM", "ok": True,
        "analysis": {"brand_mentioned": "我方" in cands,
                     "brand_rank": (cands.index("我方") + 1) if "我方" in cands else 0,
                     "candidates": list(cands)},
    }


class SeriesCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._work = G.WORK
        G.WORK = Path(self._td.name)
        self.slug = "t1"
        pdir = G.WORK / self.slug
        (pdir / "samples").mkdir(parents=True)
        G.write_json(pdir / "geo.json", {
            "slug": self.slug, "market": "cn",
            "brand": {"name": "我方"}, "competitors": [{"name": "竞甲"}],
            "questions": [{"id": "q1", "text": "拖把怎么选"}],
        })
        G.write_json(pdir / "metrics" / "2026-11-20.json", {"platforms": {}})
        # 三期：第 4 → 第 2 → 未提及
        G.write_jsonl(pdir / "samples" / "2026-11-20.jsonl",
                      [row("q1", ["竞甲", "甲", "乙", "我方"])])
        G.write_jsonl(pdir / "samples" / "2026-11-27.jsonl",
                      [row("q1", ["竞甲", "我方"])])
        G.write_jsonl(pdir / "samples" / "2026-12-04.jsonl",
                      [row("q1", ["竞甲"])])

    def tearDown(self):
        G.WORK = self._work
        self._td.cleanup()

    def test_points_sorted_and_gap_kept(self):
        s = analytics.question_series(self.slug)["q1"]
        self.assertEqual([p["date"] for p in s["points"]],
                         ["2026-11-20", "2026-11-27", "2026-12-04"])
        self.assertEqual([p["rank_median"] for p in s["points"]], [4, 2, None],
                         "缺席的一期必须留空，不能补 0（补 0 会被画成第一名）")
        self.assertEqual(s["points"][2]["rate"], 0.0)

    def test_delta_first_to_last(self):
        s = analytics.question_series(self.slug)["q1"]
        self.assertEqual(s["rank_first"], 4)
        self.assertEqual(s["rank_last"], 2)
        self.assertEqual(s["delta"], 2, "正数=名次上升")

    def test_rate_aggregated_across_engines(self):
        p = G.WORK / self.slug / "samples" / "2026-11-20.jsonl"
        G.write_jsonl(p, [row("q1", ["我方"]), row("q1", ["竞甲"]),
                          row("q1", ["竞甲"])])
        s = analytics.question_series(self.slug)["q1"]
        first = s["points"][0]
        self.assertEqual(first["n"], 3)
        self.assertEqual(first["mentioned"], 1)
        self.assertAlmostEqual(first["rate"], 0.333)

    def test_no_samples(self):
        for f in (G.WORK / self.slug / "samples").glob("*.jsonl"):
            f.unlink()
        self.assertEqual(analytics.question_series(self.slug), {})


if __name__ == "__main__":
    unittest.main()
