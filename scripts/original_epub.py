"""Original-format EPUB from the publisher markup the web reader pre-renders.

export keeps each chapter's markup snapshots in chapters/NNNN-<uid>.prerender.json.
This builds book.original.epub from them: the publisher's paragraph classes and
stylesheet, merged by the reader's character offsets (data-wr-co). The canvas text
in chapters/*.md stays the completeness reference: a chapter whose markup holds
less text than the canvas capture is refused instead of shipped short.

Usage: python3 original_epub.py BOOK_DIR [--cover FILE]
"""
from __future__ import annotations

import argparse
import html
import json
import re
import sys
import uuid
import zipfile
from html.parser import HTMLParser
from pathlib import Path

VOID = {"hr", "br", "img"}
KEEP_ATTRS = {"class", "id", "alt"}
# Inline styles in the markup are plain lengths/colours; no url() or other functions.
SAFE_STYLE = re.compile(r"\s*;?\s*(?:[a-z-]+\s*:\s*[-#\w.%\s,]+;?\s*)*")
MEDIA = {"jpg": "image/jpeg", "png": "image/png", "gif": "image/gif", "webp": "image/webp"}


class Failure(Exception):
    pass


class _Tree(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = {"tag": None, "attrs": {}, "children": []}
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = {"tag": tag, "attrs": dict(attrs), "children": []}
        self.stack[-1]["children"].append(node)
        if tag not in VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.stack[-1]["children"].append({"tag": tag, "attrs": dict(attrs), "children": []})

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i]["tag"] == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        self.stack[-1]["children"].append(data)


def _text(node):
    if isinstance(node, str):
        return node
    return "".join(_text(c) for c in node["children"])


def image_url(attrs):
    """The reader lazy-loads: src is a 1px placeholder, the real image is data-src."""
    for key in ("data-src", "src"):
        value = attrs.get(key) or ""
        if value.startswith("https://"):
            return value
    return None


def _walk(node):
    yield node
    for child in node.get("children", []) if isinstance(node, dict) else []:
        yield from _walk(child)


def _serialize(node, images, notes):
    if isinstance(node, str):
        return html.escape(node.replace("\u200b", ""), quote=False)
    if node["tag"] == "span":
        classes = (node["attrs"].get("class") or "").split()
        if "reader_footer_note" in classes:
            # WeRead pop-up note: empty span, note text in an attribute. Emit an EPUB 3
            # noteref; build() appends the matching footnote aside to the chapter.
            notes.append(node["attrs"].get("data-wr-footernote") or "")
            n = len(notes)
            return (f'<a epub:type="noteref" href="#fn{n}" id="fnref{n}" class="noteref">'
                    f'<sup>[{n}]</sup></a>')
        inner = "".join(_serialize(c, images, notes) for c in node["children"])
        if classes:  # publisher inline styles: super, bold, kt, underline ...
            return f'<span class="{html.escape(" ".join(classes))}">{inner}</span>'
        return inner  # the reader's per-character layout spans
    inner = "".join(_serialize(c, images, notes) for c in node["children"])
    attrs = "".join(f' {k}="{html.escape(v or "")}"' for k, v in node["attrs"].items() if k in KEEP_ATTRS)
    style = node["attrs"].get("style")
    if style and SAFE_STYLE.fullmatch(style):
        attrs += f' style="{html.escape(style)}"'
    if node["tag"] == "img":
        url = image_url(node["attrs"])
        if url not in images:
            raise Failure("原版排版里的插图没有本地文件：" + str(url)[:80])
        attrs += f' src="{images[url]}"' + ("" if "alt" in node["attrs"] else ' alt=""')
    if node["tag"] in VOID:
        return f"<{node['tag']}{attrs}/>"
    return f"<{node['tag']}{attrs}>{inner}</{node['tag']}>"


def image_urls(chunks):
    urls = []
    for chunk in chunks:
        tree = _Tree()
        tree.feed(chunk)
        for node in _walk(tree.root):
            if isinstance(node, dict) and node["tag"] == "img":
                url = image_url(node["attrs"])
                if url and url not in urls:
                    urls.append(url)
    return urls


def fetch_images(directory, urls):
    """Download publisher images once, with the exporter's host allowlist and redirect
    checks; returns {url: "images/<sha256>.<ext>"} cached in images/original-images.json."""
    images_dir = directory / "images"
    images_dir.mkdir(exist_ok=True)
    cache_file = images_dir / "original-images.json"
    cache = json.loads(cache_file.read_text()) if cache_file.is_file() else {}
    cache = {u: r for u, r in cache.items() if (directory / r).is_file()}
    missing = [u for u in urls if u not in cache]
    if missing:
        import asyncio
        import hashlib
        import io
        import aiohttp
        from PIL import Image
        import export_runner

        async def get(session, url):
            if not export_runner.allowed_image_url(url):
                raise Failure("插图地址不在微信读书受信任域名内：" + url[:80])
            data = await asyncio.wait_for(export_runner.image_bytes(session, url), timeout=30)
            with Image.open(io.BytesIO(data)) as im:
                ext = {"JPEG": "jpg", "PNG": "png", "GIF": "gif", "WEBP": "webp"}.get(im.format)
                im.verify()
            if not ext:
                raise Failure("插图格式不支持：" + url[:80])
            relative = "images/" + hashlib.sha256(data).hexdigest() + "." + ext
            (directory / relative).write_bytes(data)
            (directory / relative).chmod(0o600)
            return url, relative

        async def run():
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
                return [await get(session, u) for u in missing]
        try:
            cache.update(asyncio.run(run()))
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as e:
            raise Failure(f"插图下载失败（{type(e).__name__}），未生成残缺的书。") from e
        cache_file.write_text(json.dumps(cache, ensure_ascii=False, indent=1))
    return {u: cache[u] for u in urls}


def chapter_blocks(chunks, images=None):
    return chapter_content(chunks, images)[0]


def chapter_content(chunks, images=None):
    """Top-level blocks of the chapter body (union of all snapshots, in reading order)
    and the texts of the pop-up notes they reference, numbered in reading order."""
    images = images or {}
    blocks = {}
    for chunk in chunks:
        tree = _Tree()
        tree.feed(chunk)
        bodies = [n for n in tree.root["children"] if isinstance(n, dict) and "data-wr-bd" in n["attrs"]]
        for body in bodies:
            for node in body["children"]:
                if not isinstance(node, dict) or "data-wr-co" not in node["attrs"]:
                    continue
                co = int(node["attrs"]["data-wr-co"])
                if co not in blocks or len(_text(node)) > len(blocks[co][1]):
                    blocks[co] = (node, _text(node))
    notes = []
    return [(_serialize(node, images, notes), text) for node, text in (blocks[k] for k in sorted(blocks))], notes


def normalized(text):
    return re.sub(r"[\s\u200b]", "", text)


def canvas_text(md):
    """Body text of a captured chapter: drop the exporter's own "# title" line, keep
    the text of headings inside the chapter, drop image references and rules."""
    body = re.sub(r"\A#\s+[^\n]*\n", "", md)
    body = re.sub(r"(?m)^#{1,6}\s+", "", body)
    body = re.sub(r"(?m)^-{3,}\s*$", "", body)
    return normalized(re.sub(r"!\[[^\]]*\]\([^)]*\)", "", body))


def text_differences(canvas, markup, limit=3):
    """Where the canvas capture and the publisher markup disagree, ignoring the known
    dash difference (canvas draws "——" as one "—"). Each new book is checked this way."""
    import difflib
    found = []
    for tag, a1, a2, b1, b2 in difflib.SequenceMatcher(None, canvas, markup, autojunk=False).get_opcodes():
        if tag == "equal" or (tag == "insert" and set(markup[b1:b2]) <= {"—"}):
            continue
        found.append({"kind": tag, "canvas": canvas[max(0, a1-12):a2+12], "markup": markup[max(0, b1-12):b2+12]})
    return {"count": len(found), "examples": found[:limit]}


def clean_css(css):
    # Reader-only declarations (qrfullpage, qrbleed) are not CSS; drop them.
    css = re.sub(r"qr[a-z]+\s*:[^;}]*;?", "", css)
    return css.strip()


def chapter_xhtml(title, body, css_href="style.css"):
    return ('<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="zh-CN" lang="zh-CN"><head>'
            f'<title>{html.escape(title)}</title><link rel="stylesheet" type="text/css" href="{css_href}"/>'
            f'</head><body><div class="readerChapterContent">{body}</div></body></html>')


def build(directory, cover=None, partial=False):
    directory = Path(directory)
    meta = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
    chapters, style, report, used_images = [], "", [], set()
    for i, chapter in enumerate(meta["chapters"], 1):
        stem = f"{i:04d}-{chapter['id']}"
        md_path = directory / "chapters" / f"{stem}.md"
        pre_path = directory / "chapters" / f"{stem}.prerender.json"
        if not md_path.is_file():
            if partial:
                continue
            raise Failure(f"第 {i} 章没有本地正文，先完成下载。")
        md = md_path.read_text(encoding="utf-8")
        if not pre_path.is_file():
            if re.fullmatch(r"#\s+.*\n+!\[[^\]]*\]\([^)]*\)\s*", md.strip() + "\n"):
                local = re.search(r"\]\((images/[a-f0-9]{64}\.(?:jpg|png|webp))\)", md)
                if not cover and local and (directory / local[1]).is_file():
                    cover = directory / local[1]
                chapters.append(("cover", chapter["title"], None))
                continue
            raise Failure(f"第 {i} 章「{chapter['title']}」没有原版排版，需重新下载该章。")
        pre = json.loads(pre_path.read_text(encoding="utf-8"))
        style = style or pre.get("style", "")
        images = fetch_images(directory, image_urls(pre["chunks"]))
        used_images.update(images.values())
        blocks, notes = chapter_content(pre["chunks"], images)
        markup_text = normalized("".join(t for _, t in blocks))
        canvas = canvas_text(md)
        # Canvas draws "——" as one glyph; compare with dashes folded.
        fold = lambda s: s.replace("——", "—")
        if len(fold(markup_text)) < len(fold(canvas)) - 5:
            raise Failure(f"第 {i} 章「{chapter['title']}」原版排版只有 {len(markup_text)} 字，"
                          f"少于抓取正文 {len(canvas)} 字，拒绝生成。")
        report.append({"index": i, "title": chapter["title"], "markup_chars": len(markup_text), "notes": len(notes),
                       "text_differences": text_differences(canvas, markup_text),
                       "canvas_chars": len(canvas), "blocks": len(blocks)})
        asides = "".join(
            f'<aside epub:type="footnote" id="fn{n}" class="footnote"><p><a href="#fnref{n}">[{n}]</a> '
            f'{html.escape(text)}</p></aside>' for n, text in enumerate(notes, 1))
        chapters.append(("text", chapter["title"], "\n".join(m for m, _ in blocks) + asides))

    # A partial build never takes the complete book's name.
    # Stylesheet images (e.g. a page background) must ship inside the book too.
    # A stylesheet image the publisher's server no longer has (observed: a 404 page
    # background) is absent on the web page too; drop that declaration and report it.
    css_images, missing_css = {}, []
    for url in dict.fromkeys(re.findall(r"url\(\s*['\"]?(https://[^'\")\s]+)['\"]?\s*\)", style)):
        try:
            css_images.update(fetch_images(directory, [url]))
        except Failure:
            missing_css.append(url)
    used_images.update(css_images.values())
    style = re.sub(r"[a-z-]*:\s*url\(\s*['\"]?(https://[^'\")\s]+)['\"]?\s*\)\s*;?",
                   lambda m: m[0].replace(m[1], css_images[m[1]]) if m[1] in css_images else "", style)
    out = directory / ("book.original.partial.epub" if partial else "book.original.epub")
    tmp = out.with_suffix(".epub.tmp")
    book_uid = "urn:uuid:" + str(uuid.uuid5(uuid.NAMESPACE_URL, "weread:" + str(meta.get("web_id", meta.get("book_id")))))
    items, spine, nav = ['<item id="css" href="style.css" media-type="text/css"/>',
                         '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'], [], []
    with zipfile.ZipFile(tmp, "w") as z:
        z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>', compress_type=zipfile.ZIP_DEFLATED)
        z.writestr("OEBPS/style.css", clean_css(style) + "\nimg.cover{display:block;max-width:100%;max-height:100%;margin:0 auto}\naside.footnote{font-size:0.85em;text-indent:0;margin-top:0.6em}\n", compress_type=zipfile.ZIP_DEFLATED)
        cover_meta = ""
        for n, relative in enumerate(sorted(used_images), 1):
            z.writestr("OEBPS/" + relative, (directory / relative).read_bytes())
            items.append(f'<item id="img{n}" href="{relative}" media-type="{MEDIA[relative.rsplit(".", 1)[1]]}"/>')
        for i, (kind, title, body) in enumerate(chapters, 1):
            if kind == "cover":
                if not cover:
                    continue
                ext = Path(cover).suffix.lower().lstrip(".") or "jpg"
                media = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}[ext]
                z.writestr(f"OEBPS/images/cover.{ext}", Path(cover).read_bytes())
                items.append(f'<item id="cover-image" href="images/cover.{ext}" media-type="{media}" properties="cover-image"/>')
                cover_meta = '<meta name="cover" content="cover-image"/>'
                body = f'<img class="cover" src="images/cover.{ext}" alt="封面"/>'
            items.append(f'<item id="c{i}" href="c{i}.xhtml" media-type="application/xhtml+xml"/>')
            spine.append(f'<itemref idref="c{i}"/>')
            nav.append(f'<li><a href="c{i}.xhtml">{html.escape(title)}</a></li>')
            z.writestr(f"OEBPS/c{i}.xhtml", chapter_xhtml(title, body), compress_type=zipfile.ZIP_DEFLATED)
        z.writestr("OEBPS/nav.xhtml", '<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="zh-CN"><head><title>目录</title></head><body><nav epub:type="toc"><h1>目录</h1><ol>' + "".join(nav) + "</ol></nav></body></html>", compress_type=zipfile.ZIP_DEFLATED)
        dc = [f"<dc:identifier id=\"uid\">{book_uid}</dc:identifier>",
              f"<dc:title>{html.escape(meta.get('title', ''))}</dc:title>",
              f"<dc:creator>{html.escape(meta.get('author', ''))}</dc:creator>", "<dc:language>zh-CN</dc:language>"]
        if meta.get("publisher"):
            dc.append(f"<dc:publisher>{html.escape(meta['publisher'])}</dc:publisher>")
        if meta.get("isbn"):
            dc.append(f"<dc:source>urn:isbn:{html.escape(meta['isbn'])}</dc:source>")
        opf = ('<?xml version="1.0" encoding="utf-8"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">'
               '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">' + "".join(dc) +
               '<meta property="dcterms:modified">2000-01-01T00:00:00Z</meta>' + cover_meta + '</metadata>'
               '<manifest>' + "".join(items) + '</manifest><spine>' + "".join(spine) + '</spine></package>')
        z.writestr("OEBPS/content.opf", opf, compress_type=zipfile.ZIP_DEFLATED)
    tmp.replace(out)
    return {"ok": True, "epub": str(out), "chapters": report, "images": len(used_images),
            "dropped_missing_stylesheet_images": missing_css}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("directory")
    parser.add_argument("--cover")
    parser.add_argument("--partial", action="store_true", help="只用已下载的章节，输出 book.original.partial.epub")
    args = parser.parse_args()
    try:
        result = build(args.directory, args.cover, args.partial)
    except Failure as e:
        print(json.dumps({"ok": False, "message": str(e)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
