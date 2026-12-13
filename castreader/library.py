"""Book library: finds EPUBs, caches parsed books, computes pages/views, stores reading progress."""

from __future__ import annotations

import bisect
import hashlib
import json
import os
import threading
from functools import lru_cache
from pathlib import Path

from .config import ROOT, Config
from .epub import PARSER_VERSION, parse_book, read_file, read_meta

SKIP_DIRS = {".venv", "venv", "node_modules", "data", ".git", "__pycache__", "web", "castreader"}


def _file_id(path: Path) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()[:12]


class Book:
    """A parsed book plus derived structure: pages (one background image each) and views."""

    def __init__(self, book_id: str, path: str, data: dict, words_per_page: int, max_words_per_view: int):
        self.id = book_id
        self.path = path
        self.title: str = data["title"]
        self.author: str = data["author"]
        self.language: str = data["language"]
        self.description: str = data.get("description", "")
        self.cover: str | None = data.get("cover")
        self.sentences: list[str] = data["sentences"]
        self.para: list[int] = data["para"]
        self.chapters: list[dict] = data["chapters"]
        self.start_sentence: int = data.get("start_sentence", 0)
        self.max_words_per_view = max_words_per_view
        self.words = [max(1, len(s.split())) for s in self.sentences]
        self.total = len(self.sentences)
        self.sent_chapter = [0] * self.total
        for ci, ch in enumerate(self.chapters):
            for i in range(ch["start"], ch["end"]):
                self.sent_chapter[i] = ci
        self.pages: list[tuple[int, int, int]] = []  # (start, end, chapter)
        self._build_pages(words_per_page)
        self.page_starts = [p[0] for p in self.pages]
        self._views: dict[int, list[int]] = {}

    # ------------------------------------------------------------------ pages
    def _build_pages(self, wpp: int) -> None:
        for ci, ch in enumerate(self.chapters):
            page_start, wc, i = ch["start"], 0, ch["start"]
            while i < ch["end"]:
                j = i
                while j < ch["end"] and self.para[j] == self.para[i]:
                    j += 1
                para_words = sum(self.words[i:j])
                if wc > 0 and wc + para_words > wpp:
                    self.pages.append((page_start, i, ci))
                    page_start, wc = i, 0
                if para_words > wpp * 1.5:  # a huge paragraph is split at sentence level
                    for k in range(i, j):
                        if wc > 0 and wc + self.words[k] > wpp:
                            self.pages.append((page_start, k, ci))
                            page_start, wc = k, 0
                        wc += self.words[k]
                else:
                    wc += para_words
                i = j
            if page_start < ch["end"]:
                # Merge a tiny tail into the previous page of the same chapter.
                if self.pages and self.pages[-1][2] == ci and wc < wpp * 0.3:
                    prev = self.pages.pop()
                    self.pages.append((prev[0], ch["end"], ci))
                else:
                    self.pages.append((page_start, ch["end"], ci))

    def page_of(self, sentence: int) -> int:
        return max(0, bisect.bisect_right(self.page_starts, sentence) - 1)

    def page_text(self, page: int) -> str:
        start, end, _ = self.pages[page]
        out, last_para = [], None
        for i in range(start, end):
            if last_para is not None and self.para[i] != last_para:
                out.append("\n")
            out.append(self.sentences[i])
            last_para = self.para[i]
        return " ".join(out).replace(" \n ", "\n")

    # ------------------------------------------------------------------ views
    def view_starts(self, n: int) -> list[int]:
        """Fixed segmentation of the book into screens of up to n sentences (never across chapters)."""
        if n not in self._views:
            starts = []
            budget = self.max_words_per_view
            for ch in self.chapters:
                i = ch["start"]
                while i < ch["end"]:
                    starts.append(i)
                    j, w = i + 1, self.words[i]
                    while j < ch["end"] and j - i < n and w + self.words[j] <= budget:
                        w += self.words[j]
                        j += 1
                    i = j
            self._views[n] = starts
        return self._views[n]

    def view_at(self, pos: int, n: int) -> tuple[int, int, int]:
        """Return (view index, start, end) of the view containing sentence pos."""
        starts = self.view_starts(n)
        idx = max(0, bisect.bisect_right(starts, pos) - 1)
        end = starts[idx + 1] if idx + 1 < len(starts) else self.total
        return idx, starts[idx], end

    def view_by_index(self, idx: int, n: int) -> tuple[int, int]:
        starts = self.view_starts(n)
        idx = min(max(idx, 0), len(starts) - 1)
        end = starts[idx + 1] if idx + 1 < len(starts) else self.total
        return starts[idx], end

    def toc(self) -> list[dict]:
        return [{"index": i, "title": c["title"], "start": c["start"]} for i, c in enumerate(self.chapters)]


class Library:
    def __init__(self, config: Config):
        self.config = config
        self.books_dir = config.data_dir / "books"
        self.books_dir.mkdir(parents=True, exist_ok=True)
        self.upload_dir = Config.resolve_path("books")
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        self._index_file = config.data_dir / "library.json"
        self._progress_file = config.data_dir / "progress.json"
        self._lock = threading.Lock()
        self._index: dict[str, dict] = self._load_json(self._index_file)  # path -> entry
        self.progress: dict[str, dict] = self._load_json(self._progress_file)
        self._loaded: dict[str, Book] = {}

    @staticmethod
    def _load_json(path: Path) -> dict:
        try:
            return json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            return {}

    @staticmethod
    def _save_json(path: Path, data: dict) -> None:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
        tmp.replace(path)

    # ------------------------------------------------------------------ scanning
    def _epub_files(self) -> list[Path]:
        found: dict[str, Path] = {}
        for d in self.config["library"]["dirs"]:
            base = Config.resolve_path(d)
            if not base.is_dir():
                continue
            if base == ROOT:  # project folder: top level only
                for p in base.glob("*.epub"):
                    found[str(p.resolve())] = p.resolve()
                continue
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames[:] = [x for x in dirnames if x not in SKIP_DIRS and not x.startswith(".")]
                for f in filenames:
                    if f.lower().endswith(".epub"):
                        p = Path(dirpath, f).resolve()
                        found[str(p)] = p
        return sorted(found.values(), key=lambda p: p.name.lower())

    def scan(self) -> list[dict]:
        with self._lock:
            books = []
            seen_ids = set()
            changed = False
            for path in self._epub_files():
                key = str(path)
                try:
                    st = path.stat()
                except OSError:
                    continue
                entry = self._index.get(key)
                if not entry or entry.get("mtime") != st.st_mtime or entry.get("size") != st.st_size:
                    try:
                        meta = read_meta(key)
                        entry = {
                            "id": _file_id(path),
                            "path": key,
                            "mtime": st.st_mtime,
                            "size": st.st_size,
                            "title": meta.title,
                            "author": meta.author,
                            "language": meta.language,
                            "cover": meta.cover,
                        }
                    except Exception as exc:  # noqa: BLE001 - broken files are listed with the error
                        entry = {"id": hashlib.sha1(key.encode()).hexdigest()[:12], "path": key,
                                 "mtime": st.st_mtime, "size": st.st_size, "title": path.stem,
                                 "author": "", "language": "", "cover": None, "error": str(exc)}
                    self._index[key] = entry
                    changed = True
                if entry["id"] in seen_ids:
                    continue  # same file in two folders
                seen_ids.add(entry["id"])
                prog = self.progress.get(entry["id"], {})
                books.append({**entry, "progress": prog.get("fraction", 0.0), "last_read": prog.get("ts", 0)})
            gone = [k for k in self._index if not Path(k).exists()]
            for k in gone:
                del self._index[k]
                changed = True
            if changed:
                self._save_json(self._index_file, self._index)
            return books

    def entry(self, book_id: str) -> dict | None:
        for entry in self._index.values():
            if entry["id"] == book_id:
                return entry
        self.scan()
        for entry in self._index.values():
            if entry["id"] == book_id:
                return entry
        return None

    # ------------------------------------------------------------------ loading
    def load(self, book_id: str) -> Book:
        """Parse (or load the cached parse of) a book. Blocking: call from a worker thread."""
        if book_id in self._loaded:
            return self._loaded[book_id]
        entry = self.entry(book_id)
        if entry is None:
            raise KeyError(f"Unknown book {book_id}")
        cache = self.books_dir / f"{book_id}.json"
        data = None
        if cache.exists():
            try:
                data = json.loads(cache.read_text("utf-8"))
                if data.get("parser_version") != PARSER_VERSION:
                    data = None
            except (OSError, ValueError):
                data = None
        if data is None:
            data = parse_book(entry["path"])
            if not data["sentences"]:
                raise ValueError("No readable text found in this EPUB")
            self._save_json(cache, data)
        rcfg = self.config["reader"]
        book = Book(book_id, entry["path"], data, int(rcfg["words_per_page"]), int(rcfg["max_words_per_view"]))
        self._loaded[book_id] = book
        return book

    def cover_bytes(self, book_id: str) -> tuple[bytes, str] | None:
        entry = self.entry(book_id)
        if not entry or not entry.get("cover"):
            return None
        return _cover_cached(entry["path"], entry["cover"], entry.get("mtime", 0))

    # ------------------------------------------------------------------ progress
    def save_progress(self, book: Book, pos: int, ts: float) -> None:
        self.progress[book.id] = {"pos": pos, "fraction": round(pos / max(1, book.total), 4), "ts": ts}
        self.progress["_last_book"] = {"id": book.id}
        self._save_json(self._progress_file, self.progress)

    def last_book_id(self) -> str | None:
        return (self.progress.get("_last_book") or {}).get("id")

    def saved_pos(self, book_id: str) -> int | None:
        p = self.progress.get(book_id)
        return p.get("pos") if p else None


@lru_cache(maxsize=64)
def _cover_cached(path: str, name: str, _mtime: float) -> tuple[bytes, str] | None:
    data = read_file(path, name)
    if data is None:
        return None
    ext = name.rsplit(".", 1)[-1].lower()
    mime = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif",
            "webp": "image/webp", "svg": "image/svg+xml"}.get(ext, "application/octet-stream")
    return data, mime
