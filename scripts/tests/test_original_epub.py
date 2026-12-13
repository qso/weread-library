import json
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import original_epub as oe  # noqa: E402

PAGE1 = ('<div xmlns="http://www.w3.org/1999/xhtml" data-wr-bd="1" data-wr-co="1">'
         '<h2 data-wr-co="10" class="secondTitle"><span data-wr-co="11">第</span><span>一节</span></h2>'
         '<p data-wr-co="20" class="content"><span>正文——第一段</span></p>'
         '<p data-wr-co="30" class="content1-k"><span>引文</span></p></div>')
PAGE2 = ('<div xmlns="http://www.w3.org/1999/xhtml" data-wr-bd="1" data-wr-co="1">'
         '<p data-wr-co="30" class="content1-k"><span>引文</span></p>'
         '<p data-wr-co="40" class="content-b"><span>粗体&amp;小标题</span></p><hr data-wr-co="50"/></div>')


class OriginalEpubTests(unittest.TestCase):
    def test_blocks_merge_snapshots_by_offset_strip_spans_and_keep_classes(self):
        blocks = oe.chapter_blocks([PAGE2, PAGE1])
        markup = "".join(m for m, _ in blocks)
        self.assertEqual([t for _, t in blocks], ["第一节", "正文——第一段", "引文", "粗体&小标题", ""])
        self.assertIn('<p class="content1-k">引文</p>', markup)
        self.assertIn('<p class="content-b">粗体&amp;小标题</p>', markup)
        self.assertIn("<hr/>", markup)
        self.assertNotIn("span", markup)
        self.assertNotIn("data-wr", markup)

    def make_book(self, root, canvas_body, chunks):
        (root / "chapters").mkdir(parents=True)
        (root / "meta.json").write_text(json.dumps({"title": "书", "author": "作者", "web_id": "w", "chapters": [
            {"id": "1", "title": "封面"}, {"id": "2", "title": "第一节"}]}, ensure_ascii=False))
        (root / "chapters" / "0001-1.md").write_text("# 封面\n\n![封面](https://example.invalid/c.jpg)\n")
        (root / "chapters" / "0002-2.md").write_text("# 第一节\n\n" + canvas_body)
        (root / "chapters" / "0002-2.prerender.json").write_text(json.dumps(
            {"chunks": chunks, "style": ".readerChapterContent .frontCover{qrfullpage:1}.readerChapterContent .content{text-indent:2em}"}))
        cover = root / "cover.jpg"; cover.write_bytes(b"\xff\xd8\xff\xe0jpeg")
        return cover

    def test_builds_epub_with_publisher_css_and_cover(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t); cover = self.make_book(root, "正文—第一段\n\n引文\n\n粗体&小标题", [PAGE1, PAGE2])
            result = oe.build(root, cover)
            z = zipfile.ZipFile(result["epub"])
            css = z.read("OEBPS/style.css").decode()
            self.assertIn("text-indent:2em", css)
            self.assertNotIn("qrfullpage", css)
            self.assertIn("images/cover.jpg", z.read("OEBPS/content.opf").decode())
            self.assertIn('class="content1-k"', z.read("OEBPS/c2.xhtml").decode())
            self.assertEqual(z.namelist()[0], "mimetype")

    def test_markup_shorter_than_canvas_text_is_refused(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t); cover = self.make_book(root, "正文第一段\n\n引文\n\n粗体小标题\n\n这一段在原版排版快照里没有出现过所以必须拒绝", [PAGE1, PAGE2])
            with self.assertRaises(oe.Failure):
                oe.build(root, cover)

    def test_lazy_image_uses_data_src_and_local_file_and_keeps_safe_style(self):
        chunk = ('<div data-wr-bd="1"><div data-wr-co="5" class="bodyPic"><img data-wr-co="6" alt="" '
                 'src="data:image/gif;base64,AAAA" data-src="https://res.weread.qq.com/wrepub/x.jpg" '
                 'style="max-width:100px;width:100%"/><p class="imgtitle">图1</p></div>'
                 '<ul data-wr-co="9"><li style=";padding-left:35px;">一</li><li style="background:url(javascript:x)">二</li></ul></div>')
        urls = oe.image_urls([chunk])
        self.assertEqual(urls, ["https://res.weread.qq.com/wrepub/x.jpg"])
        markup = "".join(m for m, _ in oe.chapter_blocks([chunk], {urls[0]: "images/a.jpg"}))
        self.assertIn('src="images/a.jpg"', markup)
        self.assertNotIn("data:image", markup)
        self.assertIn('style="max-width:100px;width:100%"', markup)
        self.assertIn('style=";padding-left:35px;"', markup)
        self.assertNotIn("javascript", markup)

    def test_image_without_local_file_is_refused(self):
        chunk = '<div data-wr-bd="1"><p data-wr-co="5"><img data-src="https://res.weread.qq.com/x.jpg"/></p></div>'
        with self.assertRaises(oe.Failure):
            oe.chapter_blocks([chunk], {})

    def test_missing_stylesheet_image_is_dropped_and_reported_partial_name_kept(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t); cover = self.make_book(root, "正文—第一段\n\n引文\n\n粗体&小标题", [PAGE1, PAGE2])
            pre = root / "chapters" / "0002-2.prerender.json"
            data = json.loads(pre.read_text()); data["style"] += ".readerChapterContent .bm{background-image:url(https://res.weread.qq.com/gone.jpg);color:red}"
            pre.write_text(json.dumps(data))
            def fake(directory, urls):
                if urls: raise oe.Failure("404")
                return {}
            orig = oe.fetch_images; oe.fetch_images = fake
            try:
                result = oe.build(root, cover, partial=True)
            finally:
                oe.fetch_images = orig
            self.assertTrue(result["epub"].endswith("book.original.partial.epub"))
            self.assertEqual(result["dropped_missing_stylesheet_images"], ["https://res.weread.qq.com/gone.jpg"])
            css = zipfile.ZipFile(result["epub"]).read("OEBPS/style.css").decode()
            self.assertNotIn("gone.jpg", css)
            self.assertIn("color:red", css)

    def test_inline_styles_kept_and_popup_notes_become_numbered_footnotes(self):
        chunk = ('<div data-wr-bd="1"><p data-wr-co="5" class="content"><span data-wr-id="layout">甲</span>'
                 '<span class="bold"><span data-wr-id="layout">重点</span></span>'
                 '<span class="reader_footer_note js_readerFooterNote" data-wr-footernote="注一&lt;"></span>'
                 '<span class="super"><span>[1]</span></span></p>'
                 '<p data-wr-co="9" class="content">乙<span class="reader_footer_note js_readerFooterNote" data-wr-footernote="注二"></span></p></div>')
        blocks, notes = oe.chapter_content([chunk])
        markup = "".join(m for m, _ in blocks)
        self.assertIn('<span class="bold">重点</span>', markup)
        self.assertIn('<span class="super">[1]</span>', markup)
        self.assertNotIn("data-wr-id", markup)
        self.assertEqual(notes, ["注一<", "注二"])
        self.assertIn('href="#fn1"', markup); self.assertIn('href="#fn2"', markup)
        self.assertLess(markup.index('href="#fn1"'), markup.index('href="#fn2"'))

    def test_built_chapter_carries_footnote_asides(self):
        with tempfile.TemporaryDirectory() as t:
            note = '<span class="reader_footer_note js_readerFooterNote" data-wr-footernote="出处"></span>'
            root = Path(t); cover = self.make_book(root, "正文—第一段\n\n引文\n\n粗体&小标题", [PAGE1.replace("第一段</span>", "第一段</span>" + note), PAGE2])
            xhtml = zipfile.ZipFile(oe.build(root, cover)["epub"]).read("OEBPS/c2.xhtml").decode()
            self.assertIn('<aside epub:type="footnote" id="fn1"', xhtml)
            self.assertIn("出处", xhtml)
            self.assertIn('xmlns:epub="http://www.idpf.org/2007/ops"', xhtml)

    def test_text_differences_ignore_dash_and_report_real_changes(self):
        same = oe.text_differences("他说—好", "他说——好")
        self.assertEqual(same["count"], 0)
        moved = oe.text_differences("专注于[1]写作时机制。", "专注于写作时机制[1]。")
        self.assertGreater(moved["count"], 0)
        self.assertIn("[1]", moved["examples"][0]["canvas"] + moved["examples"][0]["markup"])


if __name__ == "__main__":
    unittest.main()
