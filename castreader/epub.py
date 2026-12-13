"""EPUB → chapters → paragraphs → sentences.

Only the standard library zip reader + BeautifulSoup are used, so any EPUB 2/3 works without DRM.
"""

from __future__ import annotations

import posixpath
import re
import warnings
import zipfile
from dataclasses import dataclass
from urllib.parse import unquote

from bs4 import BeautifulSoup, NavigableString, Tag, XMLParsedAsHTMLWarning

from .sentences import guess_language, normalize_lang, split_sentences

warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

PARSER_VERSION = 4

HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
LEAF_BLOCKS = {"p", "li", "pre", "dt", "dd", "figcaption", "tr", "caption", "address", "summary"}
CONTAINERS = {
    "div", "section", "article", "blockquote", "aside", "header", "footer", "main", "center", "figure",
    "table", "tbody", "thead", "tfoot", "ul", "ol", "dl", "nav", "details", "hgroup", "body", "html",
}
BLOCKISH = HEADINGS | LEAF_BLOCKS | CONTAINERS
SKIP = {"script", "style", "head", "title", "svg", "math", "img", "image", "audio", "video", "object",
        "iframe", "noscript", "hr", "rt", "rp", "template", "map"}
START_TITLES = re.compile(
    r"^(prolog\w*|prologue|chapter\b|kapitel\b|kapitel|part\b|teil\b|del\b|book\b|buch\b|bog\b|"
    r"erster teil|first part|1\b|i\b|one\b|eins\b|en\b|1\.)",
    re.IGNORECASE,
)


@dataclass
class EpubMeta:
    title: str
    author: str
    language: str
    cover: str | None  # zip path of the cover image
    description: str


def _clean(text: str) -> str:
    text = text.replace("\xad", "").replace("​", "").replace("﻿", "")
    return re.sub(r"\s+", " ", text).strip()


def _zip_path(base_dir: str, href: str) -> str:
    href = unquote(href.split("#", 1)[0])
    return posixpath.normpath(posixpath.join(base_dir, href)) if base_dir else posixpath.normpath(href)


def _read_text(zf: zipfile.ZipFile, name: str) -> bytes | None:
    try:
        return zf.read(name)
    except KeyError:
        # Some EPUBs have case or %-encoding mismatches in their manifest.
        lower = name.lower()
        for info in zf.infolist():
            if info.filename.lower() == lower or unquote(info.filename).lower() == lower:
                return zf.read(info.filename)
    return None


class _Opf:
    def __init__(self, zf: zipfile.ZipFile):
        container = BeautifulSoup(zf.read("META-INF/container.xml"), "xml")
        rootfile = container.find("rootfile")
        if rootfile is None or not rootfile.get("full-path"):
            raise ValueError("EPUB has no rootfile in META-INF/container.xml")
        self.path = rootfile["full-path"]
        self.dir = posixpath.dirname(self.path)
        raw = _read_text(zf, self.path)
        if raw is None:
            raise ValueError(f"OPF file {self.path} missing")
        self.soup = BeautifulSoup(raw, "xml")
        self.manifest: dict[str, dict] = {}
        for item in self.soup.find_all("item"):
            if item.get("id") and item.get("href"):
                self.manifest[item["id"]] = {
                    "href": item["href"],
                    "path": _zip_path(self.dir, item["href"]),
                    "type": item.get("media-type", ""),
                    "props": item.get("properties", ""),
                }

    def meta(self) -> EpubMeta:
        md = self.soup.find("metadata") or self.soup

        def first(name: str) -> str:
            el = md.find(name)
            return _clean(el.get_text()) if el else ""

        title = first("title") or "Untitled"
        author = first("creator")
        if author.count(",") == 1:  # "Sanderson, Brandon" -> "Brandon Sanderson"
            last, first_name = [p.strip() for p in author.split(",")]
            author = f"{first_name} {last}".strip()
        desc_html = first("description")
        description = _clean(BeautifulSoup(desc_html, "lxml").get_text(" ")) if desc_html else ""
        return EpubMeta(
            title=title,
            author=author,
            language=normalize_lang(first("language")),
            cover=self._cover(),
            description=description,
        )

    def _cover(self) -> str | None:
        for item in self.manifest.values():
            if "cover-image" in item["props"].split():
                return item["path"]
        meta = self.soup.find("meta", attrs={"name": "cover"})
        if meta and meta.get("content"):
            ref = meta["content"]
            if ref in self.manifest and self.manifest[ref]["type"].startswith("image/"):
                return self.manifest[ref]["path"]
            for item in self.manifest.values():
                if item["type"].startswith("image/") and posixpath.basename(item["href"]) == ref:
                    return item["path"]
        for item_id, item in self.manifest.items():
            if item["type"].startswith("image/") and "cover" in (item_id + item["href"]).lower():
                return item["path"]
        return None

    def spine(self) -> list[str]:
        spine = self.soup.find("spine")
        paths = []
        if not spine:
            return paths
        for ref in spine.find_all("itemref"):
            if ref.get("linear", "yes").lower() == "no":
                continue
            item = self.manifest.get(ref.get("idref", ""))
            if item and ("html" in item["type"] or item["path"].endswith((".xhtml", ".html", ".htm"))):
                paths.append(item["path"])
        return paths

    def toc(self, zf: zipfile.ZipFile) -> dict[tuple[str, str | None], str]:
        """Map (zip path, fragment-or-None) -> title, from the NCX (EPUB2) or nav document (EPUB3)."""
        entries: dict[tuple[str, str | None], str] = {}

        def add(base_dir: str, href: str, title: str) -> None:
            title = _clean(title)
            if not href or not title:
                return
            frag = unquote(href.split("#", 1)[1]) if "#" in href else None
            key = (_zip_path(base_dir, href), frag)
            entries.setdefault(key, title)

        nav = next((i for i in self.manifest.values() if "nav" in i["props"].split()), None)
        if nav:
            raw = _read_text(zf, nav["path"])
            if raw:
                soup = BeautifulSoup(raw, "lxml")
                navs = soup.find_all("nav")
                toc_nav = next((n for n in navs if "toc" in (n.get("epub:type") or n.get("type") or "")), None)
                for a in (toc_nav or soup).find_all("a", href=True):
                    add(posixpath.dirname(nav["path"]), a["href"], a.get_text(" "))
        spine = self.soup.find("spine")
        ncx_id = spine.get("toc") if spine else None
        ncx = self.manifest.get(ncx_id) if ncx_id else None
        if ncx is None:
            ncx = next((i for i in self.manifest.values() if i["type"] == "application/x-dtbncx+xml"), None)
        if ncx:
            raw = _read_text(zf, ncx["path"])
            if raw:
                soup = BeautifulSoup(raw, "xml")
                for point in soup.find_all("navPoint"):
                    label = point.find("navLabel")
                    content = point.find("content")
                    if label and content and content.get("src"):
                        add(posixpath.dirname(ncx["path"]), content["src"], label.get_text(" "))
        return entries


def read_meta(path: str) -> EpubMeta:
    with zipfile.ZipFile(path) as zf:
        return _Opf(zf).meta()


def read_file(path: str, name: str) -> bytes | None:
    with zipfile.ZipFile(path) as zf:
        return _read_text(zf, name)


# --------------------------------------------------------------------------- body walking


def _has_block_child(el: Tag) -> bool:
    return el.find(lambda t: isinstance(t, Tag) and t.name in BLOCKISH) is not None


def _element_text(el: Tag) -> str:
    if el.name == "tr":
        cells = [_element_text(c) for c in el.find_all(["td", "th"])]
        return " · ".join(c for c in cells if c)
    for tag in el.find_all(SKIP):
        tag.decompose()
    for br in el.find_all("br"):
        br.replace_with(" ")
    return _clean(el.get_text(""))


def _walk(el: Tag):
    """Yield ('id', str) | ('h', text, ids) | ('p', text) events in reading order."""
    inline_run: list = []

    def flush():
        if inline_run:
            text = _clean("".join(
                str(n) if isinstance(n, NavigableString) else _element_text(n) for n in inline_run
            ))
            inline_run.clear()
            if text:
                yield ("p", text)

    for child in el.children:
        if isinstance(child, NavigableString):
            # Plain text only (Comment, CData, Doctype... are NavigableString subclasses).
            if type(child) is NavigableString and (inline_run or str(child).strip()):
                inline_run.append(child)
            continue
        if not isinstance(child, Tag):
            continue
        name = (child.name or "").lower()
        if name in SKIP:
            continue
        has_blocks = _has_block_child(child)
        if name not in BLOCKISH and not has_blocks:
            # Inline element (span, em, big drop-cap...) at block level: part of a loose paragraph.
            for tag in [child, *child.find_all(id=True)]:
                if tag.get("id"):
                    yield ("id", tag["id"])
            inline_run.append(child)
            continue
        yield from flush()
        if child.get("id"):
            yield ("id", child["id"])
        if name in HEADINGS:
            for tag in child.find_all(id=True):
                yield ("id", tag["id"])
            yield ("h", _element_text(child))
        elif name in LEAF_BLOCKS or not has_blocks:
            for tag in child.find_all(id=True):
                yield ("id", tag["id"])
            yield ("p", _element_text(child))
        else:
            yield from _walk(child)
    yield from flush()


# --------------------------------------------------------------------------- book parsing


def parse_book(path: str) -> dict:
    """Parse an EPUB into a JSON-able dict with sentences, paragraph ids and chapters."""
    with zipfile.ZipFile(path) as zf:
        opf = _Opf(zf)
        meta = opf.meta()
        toc = opf.toc(zf)
        # Pass 1: collect structural events per spine document.
        events: list[tuple] = []
        for doc_path in opf.spine():
            raw = _read_text(zf, doc_path)
            if not raw:
                continue
            soup = BeautifulSoup(raw, "lxml")
            body = soup.body or soup
            events.append(("file", doc_path))
            events.extend(_walk(body))

    language = meta.language
    if not language:
        sample = " ".join(e[1] for e in events if e[0] == "p")[:40000]
        language = guess_language(sample)

    sentences: list[str] = []
    para_of: list[int] = []
    chapters: list[dict] = []
    para_id = 0
    current_file = ""
    cur: dict | None = None

    def start_chapter(title: str | None) -> dict:
        nonlocal cur
        if cur is not None and cur["start"] == len(sentences):
            # Empty chapter so far (e.g. an image-only cover page): reuse it.
            if title:
                cur["title"] = title
            return cur
        if cur is not None:
            cur["end"] = len(sentences)
        cur = {"title": title or "", "start": len(sentences), "end": len(sentences), "heading_seen": False}
        chapters.append(cur)
        return cur

    for event in events:
        kind = event[0]
        if kind == "file":
            current_file = event[1]
            start_chapter(toc.get((current_file, None)))
        elif kind == "id":
            title = toc.get((current_file, event[1]))
            if title and cur is not None:
                has_content = cur["start"] < len(sentences)
                if not has_content or (not cur["title"] and not cur["heading_seen"]):
                    cur["title"] = title
                elif cur["title"] != title:
                    start_chapter(title)
                    cur["title_from_toc_anchor"] = True
        elif kind == "h":
            text = event[1]
            if not text or not re.search(r"\w", text):
                continue
            if cur is None:
                start_chapter(text)
            elif cur.get("title_from_toc_anchor") and not cur["heading_seen"]:
                pass  # this heading is the one the TOC anchor pointed at
            elif cur["heading_seen"] and cur["start"] < len(sentences):
                start_chapter(text)
            elif not cur["title"]:
                cur["title"] = text
            cur["heading_seen"] = True
        elif kind == "p":
            text = event[1]
            if not text or not re.search(r"\w", text):
                continue  # scene breaks like "*" or "* * *"
            if cur is None:
                start_chapter(None)
            sents = split_sentences(text, language)
            if not sents:
                continue
            for s in sents:
                sentences.append(s)
                para_of.append(para_id)
            para_id += 1
    if cur is not None:
        cur["end"] = len(sentences)

    chapters = [c for c in chapters if c["end"] > c["start"]]
    for n, ch in enumerate(chapters, 1):
        if not ch["title"]:
            ch["title"] = f"Section {n}"
    clean_chapters = [{"title": c["title"], "start": c["start"], "end": c["end"]} for c in chapters]

    start_chapter_idx = 0
    for i, ch in enumerate(clean_chapters):
        if START_TITLES.match(ch["title"].strip()):
            start_chapter_idx = i
            break

    return {
        "parser_version": PARSER_VERSION,
        "title": meta.title,
        "author": meta.author,
        "language": language,
        "description": meta.description,
        "cover": meta.cover,
        "sentences": sentences,
        "para": para_of,
        "chapters": clean_chapters,
        "start_sentence": clean_chapters[start_chapter_idx]["start"] if clean_chapters else 0,
    }
