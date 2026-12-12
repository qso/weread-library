"""Access-control contracts. Live observations are identified; synthetic cases aren't live proof."""
import argparse
import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from access import reader_issue, fallback_for
from book_ids import reader_hash
import corpus
import catalogue
import runtime

try:
    import export_runner
except ModuleNotFoundError as error:
    if error.name not in ("pyppeteer", "aiohttp"):
        raise
    export_runner = None


# Observed in the real anonymous reader on 2026-11-05, book 39479676, chapter 35.
ANONYMOUS_PREVIEW = {
    "buttons":["登录后获得专属福利 · 百万好书免费读", "下一章"],
    "footer":"登录后获得专属福利 · 百万好书免费读\n下一章",
    "dialogs":"", "paywalls":"", "paywall_visible":False, "trial_end_visible":False,
}


class AccessTests(unittest.TestCase):
    def test_observed_nonmember_gate_does_not_depend_on_repeated_footer_text(self):
        # Live book 3300235025 chapter 5: 193-character preview and a next button.
        prompt="会员卡 19元/月 · 开通后即可阅读"
        for state in ({"buttons":[prompt,"下一章"]},{"footer":prompt+"\n下一章"}):
            result=reader_issue(state)
            self.assertEqual(result["code"],"ACCESS_LIMITED")
            self.assertEqual(result["access"]["reason"],"membership_required")

    def test_platform_generated_rights_page_has_a_narrow_count_exception(self):
        text="# 版权信息\n\n书名：读毛选，走出人生困局\n作者：温伯陵\n出品时间：2026-10-14\n联合策划：果麦文化\n本书由微信读书出品并制作与发行\n版权所有·侵权必究"
        self.assertEqual(corpus.quality(text,429)["issues"],[])
        self.assertEqual(corpus.quality(text,429)["source_note"],"reader_generated_copyright")
        self.assertIn("shorter_than_catalogue",corpus.quality(text.replace("本书由微信读书出品并制作与发行",""),429)["issues"])
        self.assertIn("shorter_than_catalogue",corpus.quality(text.replace("# 版权信息","# 普通章节"),429)["issues"])
    def test_observed_preview_next_button_is_not_full_access(self):
        self.assertEqual(reader_issue(ANONYMOUS_PREVIEW)["code"], "WEB_LOGIN_REQUIRED")

    def test_trial_and_entitlement_templates_override_next_button(self):
        # Templates exist in WeRead's published reader JS; nonmember live validation is separate.
        cases = [
            ("试 读 结 束", "trial_ended"),
            ("试读结束 本书为付费会员卡可读 升级付费会员卡即可阅读", "membership_required"),
            ("试读结束 仅支持单本购买", "single_purchase_required"),
            ("你的免费体验卡已到期 送你一张体验卡 · 百万好书免费读", "reading_card_required"),
            ("付费会员卡19元/月 购买全书", "membership_or_purchase_required"),
            ("购买本书 余额不足 请充值", "purchase_required"),
        ]
        for prompt, reason in cases:
            with self.subTest(reason=reason):
                result = reader_issue({"buttons":["下一章"], "paywalls":prompt, "paywall_visible":True})
                self.assertEqual(result["code"], "ACCESS_LIMITED")
                self.assertEqual(result["access"]["reason"], reason)
                self.assertTrue(fallback_for(result)["fallback"]["requires_user_consent"])

    def test_footer_reading_card_gate_with_next_button(self):
        result = reader_issue({"buttons":["送你一张体验卡 · 百万好书免费读", "下一章"]})
        self.assertEqual(result["code"], "ACCESS_LIMITED")

    def test_normal_prose_and_membership_tips_are_not_gates(self):
        self.assertIsNone(reader_issue({"buttons":["下一章"],
            "text":"本章讨论试读结束、购买本书和会员权益。", "body":"开通会员 试读结束",
            "title":"验证码原理 - 安全验证 - 微信读书"}))
        self.assertIsNone(reader_issue({"buttons":["下一章"], "footer":"你正在使用会员卡阅读付费部分\n下一章"}))

    def test_verification_rate_and_login_are_not_membership_failures(self):
        for prompt, code in (("安全验证 请拖动滑块", "HUMAN_VERIFICATION"),
                             ("操作频繁，请稍后再试", "RATE_LIMITED"),
                             ("微信扫码登录后继续阅读", "WEB_LOGIN_REQUIRED")):
            result=reader_issue({"dialogs":prompt, "paywalls":"试读结束，升级付费会员卡即可阅读"})
            self.assertEqual(result["code"],code)
            self.assertEqual(fallback_for(result),{})

    def test_api_entitlement_failure_does_not_prompt_relogin(self):
        data={"error":{"name":"WeReadApiError", "status":403, "message":"没有阅读权限，请购买本书"}}
        self.assertEqual(runtime.classify_error(data),"ACCESS_LIMITED")
        self.assertEqual(runtime.classify_error({"error":{"status":403,"message":"Forbidden"}}),"ACCESS_DENIED")
        self.assertEqual(runtime.classify_error({"error":{"status":401,"message":"需要登录"}}),"LOGIN_REQUIRED")
        self.assertEqual(runtime.classify_error({"error":{"message":"验证阅读权限失败，没有阅读权限"}}),"ACCESS_LIMITED")
        self.assertEqual(runtime.classify_error({"error":{"errCode":-2010,"message":"unknown"}}),"UPSTREAM_ERROR")


@unittest.skipIf(export_runner is None, "Run with the skill's private Python to verify the export pipeline")
class ExportAccessTests(unittest.IsolatedAsyncioTestCase):
    def test_image_redirects_are_limited_to_verified_https_hosts(self):
        self.assertTrue(export_runner.allowed_image_url("https://res.weread.qq.com/wrepub/example.jpg"))
        cdn = "https://wrco-40036.sh.gfp.tencent-cloud.com/example.jpg?sign=fixture"
        self.assertFalse(export_runner.allowed_image_url(cdn))
        self.assertTrue(export_runner.allowed_image_url(cdn, redirect=True))
        for url in ("https://127.0.0.1/image", "https://res.weread.qq.com.evil.test/a",
                    "http://res.weread.qq.com/a", "https://res.weread.qq.com:8080/a",
                    "https://user:secret@res.weread.qq.com/a", "https://other.tencent-cloud.com/a"):
            with self.subTest(url=url):
                self.assertFalse(export_runner.allowed_image_url(url, redirect=True))

    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.root=Path(self.temp.name)
        self.book=self.root/"book"
        self.catalogue_patch=patch.object(catalogue,"DATA_HOME",self.root/"library")
        self.catalogue_patch.start()
        runtime.write_json(self.book/"api-info.json",{"bookId":"53","title":"权限验收样本","author":"测试", "isAutoPay":0})
        runtime.write_json(self.book/"api-catalogue.json",{"chapters":[
            {"chapterUid":1,"title":"免费章节","wordCount":40},
            {"chapterUid":2,"title":"后续章节","wordCount":40}]})
        self.args=argparse.Namespace(mode="export",account="nonmember",expected_vid="test",visible=False,
            directory=str(self.book),book="53",limit=0,interval=0,format=["epub"])
        self.reader=unittest.mock.Mock()
        self.reader.open=AsyncMock(); self.reader.close=AsyncMock(); self.reader.identity=AsyncMock(return_value="test")
        self.reader.session_source="omni"; self.reader.page=None
        self.reader.chapter=AsyncMock(side_effect=["这是已取得的完整免费章节。"*12,
            runtime.Failure("ACCESS_LIMITED","试读结束",access={"reason":"membership_required","trial_ended":True})])

    async def asyncTearDown(self):
        self.catalogue_patch.stop(); self.temp.cleanup()

    async def execute(self):
        with patch.object(export_runner,"Reader",return_value=self.reader),patch.object(export_runner,"emit"):
            return await export_runner.execute(self.args)

    async def test_publisher_markup_snapshot_is_saved_beside_the_chapter(self):
        pre={"chunks":["<p class=\"content\">正文</p>"],"style":".readerChapterContent .content{text-indent:2em}"}
        calls=[]
        async def side(*a, **k):
            calls.append(1)
            if len(calls)==1:
                self.reader.last_prerender=pre
                return "这是已取得的完整免费章节。"*12
            raise runtime.Failure("ACCESS_LIMITED","试读结束",access={"reason":"membership_required","trial_ended":True})
        self.reader.chapter=AsyncMock(side_effect=side)
        await self.execute()
        saved=list((self.book/"chapters").glob("*.prerender.json"))
        self.assertEqual(len(saved),1)
        self.assertEqual(runtime.read_json(saved[0])["chunks"],pre["chunks"])

    async def test_gate_keeps_partial_book_without_checkpoint_or_fake_full_text(self):
        result=await self.execute()
        self.assertFalse(result["ok"])
        self.assertEqual(result["manifest"]["status"],"partial")
        self.assertEqual(result["manifest"]["captured_chapters"],1)
        self.assertEqual(result["manifest"]["missing_chapters"],1)
        self.assertTrue(result["manifest"]["artifacts"]["epub"].endswith("book.partial.epub"))
        self.assertEqual(corpus.validate_epub(result["manifest"]["artifacts"]["epub"])["spine_chapters"],1)
        self.assertNotIn("2",runtime.read_json(self.book/"checkpoints.json"))
        self.assertFalse((self.book/"chapters/0002-2.md").exists())
        self.assertEqual(self.reader.chapter.await_count,2)
        self.reader.close.assert_awaited_once()
        rebuilt=corpus.build(self.book)
        self.assertEqual(rebuilt["last_attempt"]["error"]["chapter_id"],"2")
        self.assertEqual(rebuilt["last_attempt"]["error"]["access"]["reason"],"membership_required")
        self.assertFalse(corpus.cache_status(self.book)["usable"])
        self.assertTrue(result["fallback"]["requires_user_consent"])

    async def test_auto_purchase_stops_before_loading_a_chapter(self):
        info=runtime.read_json(self.book/"api-info.json"); info["isAutoPay"]=1
        runtime.write_json(self.book/"api-info.json",info)
        result=await self.execute()
        self.assertEqual(result["error"]["code"],"AUTO_PURCHASE_ENABLED")
        self.reader.chapter.assert_not_awaited()
        self.assertEqual(result["manifest"]["captured_chapters"],0)

    async def test_rejected_session_does_not_fall_through_to_entitlement_checks(self):
        self.reader.identity.return_value=None
        result=await self.execute()
        self.assertEqual(result["error"]["code"],"WEB_LOGIN_REQUIRED")
        self.reader.chapter.assert_not_awaited()
        self.assertNotIn("fallback",result)

    async def test_delisted_flag_does_not_override_accessible_owned_content(self):
        info=runtime.read_json(self.book/"api-info.json"); info.update(soldout=1,paid=1)
        runtime.write_json(self.book/"api-info.json",info)
        self.reader.chapter.side_effect=None; self.reader.chapter.return_value="已购买用户仍可正常读取的正文。"*12
        result=await self.execute()
        self.assertTrue(result["ok"])
        self.assertEqual(result["manifest"]["status"],"catalogue_complete")

    async def test_visible_gate_prevents_completing_even_long_preview(self):
        with patch.object(export_runner,"DATA_HOME",self.root):
            reader=export_runner.Reader("test")
        reader.page=unittest.mock.Mock()
        reader.page.goto=AsyncMock(); reader.page.evaluate=AsyncMock()
        reader.page.url="https://weread.qq.com/web/reader/"+reader_hash("53")+"k"+reader_hash("2")
        reader.screen=AsyncMock(return_value={**ANONYMOUS_PREVIEW,"text":"看似完整但未获得权限的试读文本"*1000,"ready":True})
        with patch.object(asyncio,"sleep",new=AsyncMock()):
            with self.assertRaises(runtime.Failure) as raised:
                await reader.chapter(reader_hash("53"),"2")
        self.assertEqual(raised.exception.code,"WEB_LOGIN_REQUIRED")
        reader.page.evaluate.assert_not_awaited()

    async def test_horizontal_spread_is_discarded_before_reading_one_chapter(self):
        with patch.object(export_runner,"DATA_HOME",self.root):
            reader=export_runner.Reader("test")
        reader.page=unittest.mock.Mock(); reader.page.goto=AsyncMock(); reader.page.evaluate=AsyncMock()
        reader.page.url="https://weread.qq.com/web/reader/"+reader_hash("53")+"k"+reader_hash("2")
        spread={"horizontal_reader":True,"text":"两章混在同一跨页中","ready":True,"buttons":[]}
        chapter={"horizontal_reader":False,"text":"只有所请求章节的正文","ready":True,"buttons":["下一章"]}
        reader.screen=AsyncMock(side_effect=[spread]+[chapter]*6)
        reader.use_scroll_reader=AsyncMock()
        with patch.object(asyncio,"sleep",new=AsyncMock()):
            text=await reader.chapter(reader_hash("53"),"2")
        reader.use_scroll_reader.assert_awaited_once()
        self.assertEqual(text,chapter["text"])

    def paging_reader(self, screens):
        with patch.object(export_runner,"DATA_HOME",self.root):
            reader=export_runner.Reader("test")
        reader.page=unittest.mock.Mock(); reader.page.goto=AsyncMock(); reader.page.evaluate=AsyncMock()
        reader.page.url="https://weread.qq.com/web/reader/"+reader_hash("53")+"k"+reader_hash("2")
        button=unittest.mock.Mock(); button.click=AsyncMock()
        handle=unittest.mock.Mock(); handle.asElement=unittest.mock.Mock(return_value=button)
        reader.page.evaluateHandle=AsyncMock(return_value=handle)
        reader.screen=AsyncMock(side_effect=screens)
        return reader, button

    async def test_stray_next_page_after_whole_chapter_returns_without_clicking(self):
        # Observed: page one held all 10629 catalogue words yet the footer still said 下一页.
        page={"text":"整章正文"*500,"ready":True,"buttons":["下一页"]}
        reader,button=self.paging_reader([page]*10)
        with patch.object(asyncio,"sleep",new=AsyncMock()):
            text=await reader.chapter(reader_hash("53"),"2",expected_words=2000)
        self.assertEqual(text,page["text"])
        button.click.assert_not_awaited()

    async def test_page_that_never_paints_stops_quickly_when_text_is_short(self):
        page={"text":"前半章"*100,"ready":True,"buttons":["下一页"]}
        blank={"text":"","ready":False,"buttons":["下一页"]}
        reader,button=self.paging_reader([page]*4+[blank]*50)
        with patch.object(asyncio,"sleep",new=AsyncMock()):
            with self.assertRaises(runtime.Failure) as raised:
                await reader.chapter(reader_hash("53"),"2",expected_words=2000,page_wait=0)
        self.assertEqual(raised.exception.code,"PAGE_STUCK")
        button.click.assert_awaited_once()

    async def test_without_catalogue_count_never_shortcuts_and_stuck_page_fails(self):
        page={"text":"前半章"*100,"ready":True,"buttons":["下一页"]}
        blank={"text":"","ready":False,"buttons":["下一页"]}
        reader,button=self.paging_reader([page]*4+[blank]*50)
        with patch.object(asyncio,"sleep",new=AsyncMock()):
            with self.assertRaises(runtime.Failure) as raised:
                await reader.chapter(reader_hash("53"),"2",expected_words=0,page_wait=0)
        self.assertEqual(raised.exception.code,"PAGE_STUCK")
        button.click.assert_awaited_once()

    async def test_real_multi_page_chapter_is_joined_with_a_pointer_click(self):
        one={"text":"第一页"*100,"ready":True,"buttons":["下一页"]}
        two={"text":"第二页"*100,"ready":True,"buttons":["下一章"]}
        reader,button=self.paging_reader([one]*4+[two]*6)
        with patch.object(asyncio,"sleep",new=AsyncMock()):
            text=await reader.chapter(reader_hash("53"),"2",expected_words=600)
        self.assertEqual(text,one["text"]+"\n\n"+two["text"])
        button.click.assert_awaited_once()

    async def test_short_real_tail_page_is_still_fetched(self):
        # Page one holds 95% of the catalogue count; the 5% tail page must not be dropped.
        one={"text":"甲"*950,"ready":True,"buttons":["下一页"]}
        two={"text":"乙"*50,"ready":True,"buttons":["下一章"]}
        reader,button=self.paging_reader([one]*4+[two]*6)
        with patch.object(asyncio,"sleep",new=AsyncMock()):
            text=await reader.chapter(reader_hash("53"),"2",expected_words=1000)
        self.assertEqual(text,one["text"]+"\n\n"+two["text"])
        button.click.assert_awaited_once()

    async def test_painted_next_page_that_is_slow_to_settle_is_not_called_stuck(self):
        one={"text":"第一页"*100,"ready":True,"buttons":["下一页"]}
        settling={"text":"第二页"*100,"ready":False,"buttons":["下一章"]}
        two={"text":"第二页"*100,"ready":True,"buttons":["下一章"]}
        reader,button=self.paging_reader([one]*4+[settling]*5+[two]*6)
        with patch.object(asyncio,"sleep",new=AsyncMock()):
            text=await reader.chapter(reader_hash("53"),"2",expected_words=600,page_wait=0)
        self.assertEqual(text,one["text"]+"\n\n"+two["text"])

    async def test_unclickable_next_button_fails_the_chapter_not_the_run(self):
        page={"text":"前半章"*100,"ready":True,"buttons":["下一页"]}
        blank={"text":"","ready":False,"buttons":["下一页"]}
        reader,button=self.paging_reader([page]*4+[blank]*50)
        button.click.side_effect=export_runner.pyppeteer.errors.PyppeteerError("Node is either not visible or not an HTMLElement")
        with patch.object(asyncio,"sleep",new=AsyncMock()):
            with self.assertRaises(runtime.Failure) as raised:
                await reader.chapter(reader_hash("53"),"2",expected_words=2000,page_wait=0)
        self.assertEqual(raised.exception.code,"PAGE_STUCK")

    async def test_chapter_opened_on_its_last_page_rewinds_and_collects_from_page_one(self):
        # Observed: the reader opened a 11901-word chapter directly on its 1767-word last page.
        last={"text":"末页"*100,"ready":True,"buttons":["上一页","下一章"]}
        first={"text":"首页"*400,"ready":True,"buttons":["下一页"]}
        reader,button=self.paging_reader([last]*6+[first]*5+[last]*6)
        with patch.object(asyncio,"sleep",new=AsyncMock()):
            text=await reader.chapter(reader_hash("53"),"2",expected_words=1000)
        self.assertEqual(text,first["text"]+"\n\n"+last["text"])
        self.assertEqual(button.click.await_count,2)
        labels=[c.args[1] for c in reader.page.evaluateHandle.await_args_list]
        self.assertEqual(labels,["上一页","下一页"])

    async def test_rewind_happens_once_and_short_chapter_is_left_to_quality_check(self):
        last={"text":"末页"*100,"ready":True,"buttons":["上一页","下一章"]}
        first={"text":"首页"*100,"ready":True,"buttons":["下一页"]}
        reader,button=self.paging_reader([last]*6+[first]*5+[last]*6+[first]*20)
        with patch.object(asyncio,"sleep",new=AsyncMock()):
            text=await reader.chapter(reader_hash("53"),"2",expected_words=5000)
        self.assertEqual(text,first["text"]+"\n\n"+last["text"])
        self.assertEqual(button.click.await_count,2)

    async def test_context_swap_during_page_turn_is_retried_not_fatal(self):
        last={"text":"末页"*100,"ready":True,"buttons":["上一页","下一章"]}
        first={"text":"首页"*400,"ready":True,"buttons":["下一页"]}
        swap=export_runner.pyppeteer.errors.ElementHandleError("Evaluation failed: Error: Execution context was destroyed, most likely because of a navigation.")
        reader,button=self.paging_reader([last]*6+[swap]+[first]*5+[last]*6)
        reader.page.evaluateHandle.side_effect=[swap, reader.page.evaluateHandle.return_value]
        with patch.object(asyncio,"sleep",new=AsyncMock()):
            text=await reader.chapter(reader_hash("53"),"2",expected_words=1000,page_wait=30)
        self.assertEqual(text,first["text"]+"\n\n"+last["text"])

    async def test_reader_load_failure_retries_twice_then_stops_clearly(self):
        failed={"text":"","ready":False,"buttons":[],"body":"加载失败，请点击重试"}
        reader,button=self.paging_reader([failed]*400)
        clock=iter(range(0,100000,3))
        with patch.object(asyncio,"sleep",new=AsyncMock()), patch.object(export_runner.time,"monotonic",side_effect=lambda: next(clock)):
            with self.assertRaises(runtime.Failure) as raised:
                await reader.chapter(reader_hash("53"),"2",expected_words=100,timeout=10**6)
        self.assertEqual(raised.exception.code,"LOAD_FAILED")
        retries=[c for c in reader.page.evaluate.await_args_list if "重试" in c.args[0]]
        self.assertEqual(len(retries),2)

    async def test_reader_recovers_after_one_load_failure(self):
        failed={"text":"","ready":False,"buttons":[],"body":"加载失败，请点击重试"}
        ok={"text":"正文"*100,"ready":True,"buttons":["下一章"],"body":""}
        reader,button=self.paging_reader([failed]*4+[ok]*8)
        clock=iter(range(0,100000,3))
        with patch.object(asyncio,"sleep",new=AsyncMock()), patch.object(export_runner.time,"monotonic",side_effect=lambda: next(clock)):
            text=await reader.chapter(reader_hash("53"),"2",expected_words=200,timeout=10**6)
        self.assertEqual(text,ok["text"])

    async def test_short_two_page_chapter_is_not_cut_by_the_minimum_slack(self):
        # 300 catalogue words: page one with 262 must not count as the whole chapter.
        one={"text":"甲"*262,"ready":True,"buttons":["下一页"]}
        two={"text":"乙"*38,"ready":True,"buttons":["下一章"]}
        reader,button=self.paging_reader([one]*4+[two]*6)
        with patch.object(asyncio,"sleep",new=AsyncMock()):
            text=await reader.chapter(reader_hash("53"),"2",expected_words=300)
        self.assertEqual(text,one["text"]+"\n\n"+two["text"])


class ReflowTests(unittest.TestCase):
    WIDE = "这是一行宽度已经排满到页面边缘的中文正文内容用于测试折行合并"  # 30 wide chars

    def chapter(self, extra=""):
        body = "\n\n".join(self.WIDE + "\n" + self.WIDE + "\n结尾短行。" for _ in range(6))
        return "# 前言\n\n## 前言\n\n" + body + extra

    def test_wrapped_lines_are_joined_and_short_last_line_kept_in_paragraph(self):
        out = corpus.reflow("前言", self.chapter())
        self.assertIn(self.WIDE + self.WIDE + "结尾短行。", out)
        self.assertNotIn(self.WIDE + "\n", out)

    def test_repeated_title_heading_and_zero_width_spaces_are_dropped(self):
        out = corpus.reflow("前言", self.chapter().replace("。", "\u200b。"))
        self.assertEqual(out.count("前言"), 1)
        self.assertNotIn("\u200b", out)

    def test_short_label_lines_are_not_joined(self):
        out = corpus.reflow("前言", self.chapter("\n\n书名：某书\n作者：某人"))
        self.assertIn("书名：某书\n作者：某人", out)

    def test_rights_page_with_few_lines_is_left_alone(self):
        page = "# 版权信息\n\n书名：一本用于测试的示例图书：副标题\n作者：示例作者\n\n本书由某公司授权微信读书进行制作与发行\n版权所有 · 侵权必究"
        out = corpus.reflow("版权信息", page)
        self.assertIn("制作与发行\n版权所有", out)
        self.assertIn("副标题\n作者：示例作者", out)

    def test_latin_words_across_a_wrap_keep_a_space(self):
        text = self.chapter("\n\n" + self.WIDE[:-4] + "of world\nReligions met")
        self.assertIn("of world Religions", corpus.reflow("前言", text))


class BrowserScriptSyntaxTests(unittest.TestCase):
    def test_page_scripts_parse_as_javascript(self):
        # Page scripts are mocked in the other tests, so check their syntax with Node.
        import inspect, re as regex, subprocess
        node = runtime.node_path()
        if not node:
            self.skipTest("node unavailable")
        source = inspect.getsource(export_runner)
        quote = '"' * 3
        bodies = regex.findall(quote + r"(\(\w*\)\s*=>.*?)" + quote, source, regex.S)
        self.assertGreaterEqual(len(bodies), 3)
        for body in bodies:
            js = eval(quote + body + quote)  # same escapes Python applies at runtime
            r = subprocess.run([node, "-e", "new Function('return (' + process.argv[1] + ')')", js],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr[-300:])


if __name__=="__main__":
    unittest.main()
