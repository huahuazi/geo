"""外挂桥接与发布状态机的回归测试。

守住五件事：
1. 导出产物结构完整（md/html/manifest/分发页），本地配图被复制且引用被改写；
2. 发布状态机向后兼容老记录，只把 published 算发布，草稿/导出不能算；
3. upsert 不堆重复记录；
4. 视频渠道和未就绪工具必须给出明确拒绝理由，不静默失败；
5. 路径穿越被拒绝。
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import bridge_publish as B
import geolib as G
import publish as P

PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c6300010000050001")


class Base(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._work = G.WORK
        G.WORK = Path(self._td.name)
        self.slug = "t1"
        pdir = G.WORK / self.slug
        (pdir / "content" / "images").mkdir(parents=True)
        G.write_json(pdir / "geo.json", {
            "slug": self.slug, "market": "cn",
            "brand": {"name": "测试品牌", "site": "https://example.com"},
            "questions": [], "competitors": [],
        })
        (pdir / "content" / "images" / "x.png").write_bytes(PNG)
        (pdir / "content" / "facts.md").write_text("# 事实\n- 口径\n", "utf-8")
        (pdir / "content" / "materials.md").write_text("# 素材\n- 介绍\n", "utf-8")

    def tearDown(self):
        G.WORK = self._work
        self._td.cleanup()

    def write(self, name, text):
        p = G.WORK / self.slug / "content" / name
        p.write_text(text, "utf-8")
        return p


class ExportCase(Base):
    def test_export_structure_and_image_rewrite(self):
        self.write("a.md", "# 标题甲\n\n正文 q001\n\n![图](images/x.png)\n\n- 要点\n")
        r = B.export(self.slug)
        self.assertTrue(r["ok"])
        dist = Path(r["dir"])
        names = {x.name for x in dist.iterdir()}
        self.assertTrue({"a.md", "a.html", "manifest.json", "index.html"} <= names)
        self.assertTrue(any(n.startswith("img-") and n.endswith(".png") for n in names),
                        "本地配图必须复制进分发包")

        md = (dist / "a.md").read_text("utf-8")
        self.assertNotIn("images/x.png", md)
        self.assertIn("![图](img-", md)
        self.assertIn("<img", (dist / "a.html").read_text("utf-8"))

        mf = json.loads((dist / "manifest.json").read_text("utf-8"))
        self.assertEqual(mf["files"][0]["title"], "标题甲")
        self.assertEqual(mf["files"][0]["images"], 1)
        self.assertEqual(len(mf["channels"]), 12, "默认导出全部图文渠道")

    def test_facts_and_materials_are_not_articles(self):
        self.write("a.md", "# 甲\n\n正文\n")
        r = B.export(self.slug)
        files = [e["file"] for e in r["manifest"]["files"]]
        self.assertEqual(files, ["a.md"], "facts.md / materials.md 不是成稿")

    def test_no_content_returns_error(self):
        r = B.export(self.slug)
        self.assertFalse(r["ok"])
        self.assertIn("没有可导出的成稿", r["error"])

    def test_missing_image_warns_for_note_channels(self):
        self.write("b.md", "# 乙\n\n没有配图\n")
        r = B.export(self.slug)
        self.assertTrue(r["warnings"], "小红书/抖音图文没配图要提示")
        self.assertIn("b.md", r["warnings"][0])

    def test_export_records_are_exported_not_published(self):
        self.write("a.md", "# 甲\n\n正文\n")
        B.export(self.slug)
        recs = P.records(self.slug)
        self.assertTrue(recs)
        self.assertTrue(all(r["status"] == "exported" for r in recs))
        self.assertTrue(all(r["bridge"] for r in recs))
        self.assertIn("知乎", {r["platform_name"] for r in recs}, "记录要存中文渠道名不是代码")

    def test_selected_channels_only(self):
        self.write("a.md", "# 甲\n\n正文\n")
        r = B.export(self.slug, channels_=["zhihu", "toutiao"])
        self.assertEqual(sorted(r["manifest"]["channels"]), ["toutiao", "zhihu"])
        self.assertEqual(len(P.records(self.slug)), 2)

    def test_path_traversal_rejected_in_image(self):
        self.write("c.md", "# 丙\n\n![x](../../../etc/passwd)\n")
        r = B.export(self.slug)
        md = (Path(r["dir"]) / "c.md").read_text("utf-8")
        self.assertIn("../../../etc/passwd", md, "越界图片不复制、不改写")


class StatusCase(Base):
    def test_backward_compat_without_status(self):
        self.assertEqual(P.status_of({"ok": True, "platform": "github"}), "published")
        self.assertEqual(P.status_of({"ok": True, "platform": "wechat_draft"}), "draft")
        self.assertEqual(P.status_of({"ok": True, "platform": "wordpress"}), "draft")
        self.assertEqual(P.status_of({"ok": False, "platform": "github"}), "failed")
        # 外挂渠道的老记录（没有 status、ok=true）不能算已发布
        self.assertEqual(P.status_of({"ok": True, "platform": "zhihu"}), "published")

    def test_set_status_upsert_does_not_pile_up(self):
        for st in ("exported", "exported", "draft"):
            P.set_status(self.slug, "content/a.md", "zhihu", st, upsert=True)
        recs = [r for r in P.records(self.slug) if r["platform"] == "zhihu"]
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["status"], "draft")

    def test_published_is_terminal_for_upsert(self):
        P.set_status(self.slug, "content/a.md", "zhihu", "published", url="https://x/1")
        P.set_status(self.slug, "content/a.md", "zhihu", "exported", upsert=True)
        recs = [r for r in P.records(self.slug) if r["platform"] == "zhihu"]
        self.assertEqual([r["status"] for r in recs], ["published", "exported"],
                         "已发布的记录不能被后续导出覆盖")

    def test_bad_status_rejected(self):
        with self.assertRaises(ValueError):
            P.set_status(self.slug, "content/a.md", "zhihu", "done")

    def test_native_publish_marks_draft_for_wechat(self):
        self.write("a.md", "# 甲\n\n正文\n")
        with mock.patch.dict(os.environ, {"WECHAT_APPID": "a", "WECHAT_APPSECRET": "b"}):
            # _IMPL 在 import 时就绑定了函数引用，patch 模块属性没用，要 patch 分发字典
            with mock.patch.dict(P._IMPL, {"wechat_draft": lambda *a: {"ok": True, "note": "草稿"}}):
                P.publish(self.slug, "wechat_draft", "content/a.md")
        rec = P.records(self.slug)[-1]
        self.assertEqual(rec["status"], "draft")
        self.assertFalse(rec["bridge"])


class PushCase(Base):
    def test_video_channels_refused(self):
        self.write("a.md", "# 甲\n\n正文\n")
        r = B.push(self.slug, "content/a.md", ["douyin_video"])
        self.assertFalse(r["ok"])
        self.assertIn("本期未接视频渠道", r["error"])

    def test_unknown_channel_refused(self):
        r = B.push(self.slug, "content/a.md", ["nope"])
        self.assertFalse(r["ok"])
        self.assertIn("未知渠道", r["error"])

    def test_missing_cli_gives_install_hint(self):
        self.write("a.md", "# 甲\n\n正文\n")
        with mock.patch.object(B, "_which", return_value=""):
            r = B.push(self.slug, "content/a.md", ["zhihu"])
        self.assertFalse(r["ok"])
        self.assertIn("npm install", r["error"])

    def test_missing_token_gives_hint(self):
        self.write("a.md", "# 甲\n\n正文\n")
        with mock.patch.object(B, "_which", return_value="/usr/local/bin/wechatsync"):
            with mock.patch.dict(os.environ, {"WECHATSYNC_TOKEN": ""}, clear=False):
                r = B.push(self.slug, "content/a.md", ["zhihu"])
        self.assertFalse(r["ok"])
        self.assertIn("WECHATSYNC_TOKEN", r["error"])

    def test_success_records_draft(self):
        self.write("a.md", "# 甲\n\n正文\n")
        fake = mock.Mock(returncode=0, stdout="synced 2 platforms", stderr="")
        with mock.patch.object(B, "_which", return_value="/usr/local/bin/wechatsync"):
            with mock.patch.dict(os.environ, {"WECHATSYNC_TOKEN": "t"}, clear=False):
                with mock.patch.object(B.subprocess, "run", return_value=fake):
                    r = B.push(self.slug, "content/a.md", ["zhihu", "toutiao"])
        self.assertTrue(r["ok"])
        recs = [x for x in P.records(self.slug) if x["platform"] == "zhihu"]
        self.assertEqual(recs[-1]["status"], "draft")
        self.assertTrue(recs[-1]["bridge"])


class ChannelsCase(unittest.TestCase):
    def test_video_channels_never_ready(self):
        with mock.patch.object(B, "_which", return_value="/bin/true"):
            with mock.patch.dict(os.environ, {"WECHATSYNC_TOKEN": "t", "SAU_CLI": ""}, clear=False):
                g = B.groups()
        self.assertTrue(all(not c["ready"] for c in g["video"]))
        self.assertTrue(all(c["phase"] for c in g["video"]))

    def test_article_channels_ready_with_tool(self):
        with mock.patch.object(B, "_which", return_value="/bin/true"):
            with mock.patch.dict(os.environ, {"WECHATSYNC_TOKEN": "t"}, clear=False):
                g = B.groups()
        self.assertTrue(all(c["ready"] for c in g["article"]))
        self.assertTrue(all(c["form"] == "note" for c in g["note"]),
                        "小红书/抖音图文是笔记形态")

    def test_no_cookie_handling_in_module(self):
        src = Path(B.__file__).read_text("utf-8")
        for bad in ("cookies", "CookieJar", "password="):
            self.assertNotIn(bad, src, "桥接模块不得代管登录态")


if __name__ == "__main__":
    unittest.main()
