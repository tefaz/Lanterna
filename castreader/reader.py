"""The shared reading session: one book + position, mirrored on every connected screen."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor

from .config import Config
from .imagegen import ImageService
from .library import Book, Library
from .sentences import lang_name
from .translate import TranslationService

log = logging.getLogger("castreader.reader")

TARGET_LANGS = ("en", "da")


class Reader:
    def __init__(self, config: Config, library: Library, translator: TranslationService, images: ImageService,
                 executor: ThreadPoolExecutor):
        self.config = config
        self.library = library
        self.translator = translator
        self.images = images
        self.executor = executor
        self.cast = None  # set by the server (CastManager)
        self.book: Book | None = None
        self.pos = 0
        self.seq = 0
        self.nav_seq = 0
        self.loading: str | None = None
        self.error: str | None = None
        self.subscribers: set[asyncio.Queue] = set()
        self.last_image: dict[str, str] = {}  # book id -> last ready image key
        self._broadcast_handle: asyncio.TimerHandle | None = None
        self._work_task: asyncio.Task | None = None
        self._save_handle: asyncio.TimerHandle | None = None

    # ------------------------------------------------------------------ settings
    @property
    def rs(self) -> dict:
        return self.config["reader"]

    @property
    def n(self) -> int:
        return max(1, min(6, int(self.rs["sentences_per_view"])))

    def target_langs(self) -> list[str]:
        src = self.book.language if self.book else ""
        return [lang for lang in TARGET_LANGS if lang != src]

    def shown_langs(self) -> list[str]:
        return [lang for lang in self.target_langs() if self.rs.get(f"show_{lang}")]

    # ------------------------------------------------------------------ actions
    async def open(self, book_id: str) -> None:
        self.loading, self.error = book_id, None
        self.broadcast()
        loop = asyncio.get_running_loop()
        try:
            book = await loop.run_in_executor(self.executor, self.library.load, book_id)
        except Exception as exc:  # noqa: BLE001
            log.exception("Opening book failed")
            self.loading, self.error = None, f"Could not open book: {exc}"
            self.broadcast()
            return
        self.book = book
        saved = self.library.saved_pos(book_id)
        pos = saved if saved is not None and 0 <= saved < book.total else book.start_sentence
        self.pos = book.view_at(pos, self.n)[1]
        self.loading = None
        self._moved()

    async def nav(self, action: str, value=None) -> None:
        book = self.book
        if not book:
            return
        n = self.n
        idx, start, _ = book.view_at(self.pos, n)
        if action == "next":
            pos = book.view_by_index(idx + 1, n)[0]
        elif action == "prev":
            pos = book.view_by_index(idx - 1, n)[0]
        elif action == "chapter":
            ci = max(0, min(len(book.chapters) - 1, int(value)))
            pos = book.chapters[ci]["start"]
        elif action == "next_chapter":
            ci = min(len(book.chapters) - 1, book.sent_chapter[start] + 1)
            pos = book.chapters[ci]["start"]
        elif action == "prev_chapter":
            ci = book.sent_chapter[start]
            pos = book.chapters[ci]["start"] if start > book.chapters[ci]["start"] else book.chapters[max(0, ci - 1)]["start"]
        elif action == "progress":
            pos = int(float(value) * (book.total - 1))
        elif action == "sentence":
            pos = int(value)
        elif action == "page":
            pos = book.pages[max(0, min(len(book.pages) - 1, int(value)))][0]
        else:
            raise ValueError(f"unknown action {action}")
        pos = max(0, min(book.total - 1, pos))
        new_pos = book.view_at(pos, n)[1]
        if new_pos != self.pos:
            self.pos = new_pos
            self._moved()

    async def update_settings(self, changes: dict) -> None:
        mapping = {
            "sentences_per_view": ("reader", "sentences_per_view", lambda v: max(1, min(6, int(v)))),
            "show_original": ("reader", "show_original", bool),
            "show_en": ("reader", "show_en", bool),
            "show_da": ("reader", "show_da", bool),
            "layout": ("reader", "layout", lambda v: v if v in ("stacked", "interleaved") else "stacked"),
            "font_scale": ("reader", "font_scale", lambda v: max(0.6, min(1.6, float(v)))),
            "translation_provider": ("translation", "provider",
                                     lambda v: v if v in ("google", "marian", "ollama", "off") else "google"),
            "images_enabled": ("images", "enabled", bool),
            "hide_text": ("reader", "hide_text", bool),
            "cast_mode": ("cast", "mode", lambda v: v if v in ("image", "live") else "image"),
        }
        for key, value in changes.items():
            if key not in mapping:
                continue
            section, name, conv = mapping[key]
            self.config.set_runtime(section, name, conv(value))
        if self.book and "sentences_per_view" in changes:
            self.pos = self.book.view_at(self.pos, self.n)[1]
            self.nav_seq += 1
        self._schedule_work()
        self.broadcast()

    def regenerate_image(self) -> None:
        if self.book:
            page = self.book.page_of(self.pos)
            self.images.regenerate(self.book, page)
            self.broadcast()

    # ------------------------------------------------------------------ background work
    def _moved(self) -> None:
        self.nav_seq += 1
        self._schedule_save()
        self._schedule_work()
        self.broadcast()

    def _schedule_save(self) -> None:
        if self._save_handle:
            self._save_handle.cancel()
        loop = asyncio.get_running_loop()
        book, pos = self.book, self.pos
        self._save_handle = loop.call_later(1.0, lambda: self.library.save_progress(book, pos, time.time()))

    def _schedule_work(self) -> None:
        if not self.book:
            return
        if self._work_task and not self._work_task.done():
            self._work_task.cancel()
        self._work_task = asyncio.create_task(self._work(self.book, self.pos))

    async def _work(self, book: Book, pos: int) -> None:
        n = self.n
        idx, start, end = book.view_at(pos, n)
        # Images first (they take longest): current page, then the next one(s).
        if self.images.enabled:
            page = book.page_of(start)
            last_page = book.page_of(end - 1)
            ahead = int(self.config["images"].get("prefetch_pages", 1))
            pages = list(dict.fromkeys([page, last_page] + [last_page + k for k in range(1, ahead + 1)]))
            self.images.request_pages(book, pages)
        langs = self.shown_langs()
        if not langs or self.translator.provider == "off":
            return
        try:
            current = list(range(start, end))
            results = await asyncio.gather(*(self.translator.ensure(book, current, lang) for lang in langs))
            if any(results) or self.translator.last_error:
                self.broadcast()
            # Prefetch the next two screens.
            for k in (1, 2):
                s, e = book.view_by_index(idx + k, n)
                if s <= start:
                    break
                await asyncio.gather(*(self.translator.ensure(book, list(range(s, e)), lang) for lang in langs))
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            log.exception("Translation work failed")

    def on_image_event(self, book_id: str, page: int) -> None:
        if self.book and self.book.id == book_id:
            _, start, end = self.book.view_at(self.pos, self.n)
            if self.book.page_of(start) <= page <= self.book.page_of(end - 1) + 1:
                self.broadcast()

    # ------------------------------------------------------------------ view payload
    def build_view(self, pos: int | None = None) -> dict:
        rs = self.rs
        base = {
            "type": "view",
            "seq": self.seq,
            "nav": self.nav_seq,
            "loading": self.loading,
            "error": self.error,
            "settings": {
                "sentences_per_view": self.n,
                "show_original": bool(rs["show_original"]),
                "show_en": bool(rs["show_en"]),
                "show_da": bool(rs["show_da"]),
                "layout": rs["layout"],
                "font_scale": float(rs["font_scale"]),
                "hide_text": bool(rs.get("hide_text")),
                "translation_provider": self.translator.provider,
                "images_enabled": bool(self.config["images"]["enabled"]),
                "cast_mode": self.config["cast"]["mode"],
            },
            "cast": self.cast.status() if self.cast else None,
            "image_backend": self.images.backend_status(),
            "book": None,
        }
        book = self.book
        if not book:
            return base
        n = self.n
        vidx, start, end = book.view_at(self.pos if pos is None else pos, n)
        langs = self.target_langs()
        shown = self.shown_langs()
        trs = {lang: self.translator.cached(book, list(range(start, end)), lang) for lang in shown}
        sentences = []
        pending = False
        for i in range(start, end):
            tr = {}
            for lang in shown:
                t = trs[lang].get(i)
                if t:
                    tr[lang] = t
                elif self.translator.provider != "off" and not self.translator.is_failed(book.id, i, lang):
                    pending = True
            sentences.append({
                "i": i,
                "text": book.sentences[i],
                "para_start": i == 0 or book.para[i] != book.para[i - 1],
                "tr": tr,
            })
        page = book.page_of(start)
        img = self.images.info(book, page)
        if img["status"] == "ready":
            self.last_image[book.id] = self.images.key(book, page)
        fallback_key = self.last_image.get(book.id)
        if not fallback_key and img["status"] != "ready":
            for p in range(page - 1, max(-1, page - 6), -1):  # nearest earlier page that has art
                if self.images.path(self.images.key(book, p)).exists():
                    fallback_key = self.images.key(book, p)
                    self.last_image[book.id] = fallback_key
                    break
        cover_url = f"/api/books/{book.id}/cover" if book.cover else None
        ch = book.sent_chapter[start]
        starts = book.view_starts(n)
        base.update({
            "book": {"id": book.id, "title": book.title, "author": book.author, "language": book.language,
                     "language_name": lang_name(book.language), "cover": cover_url},
            "chapter": {"index": ch, "title": book.chapters[ch]["title"], "count": len(book.chapters)},
            "page": {"index": page, "count": len(book.pages), **img},
            "fallback_image": f"/images/{fallback_key}.jpg" if fallback_key else cover_url,
            "view": {"index": vidx, "count": len(starts)},
            "pos": start,
            "end": end,
            "total": book.total,
            "progress": round(start / max(1, book.total - 1), 4),
            "sentences": sentences,
            "langs": langs,
            "translation_pending": pending,
            "translation_error": self.translator.last_error,
            "image_error": self.images.last_error,
            "image_seconds": self.images.last_seconds,
            "prompt_mode": self.images.prompts.last_mode,
        })
        return base

    def neighbour_views(self) -> tuple[dict | None, dict | None]:
        """Views of the previous and next screen (for the Chromecast queue), or None at the ends."""
        if not self.book:
            return None, None
        idx, start, _ = self.book.view_at(self.pos, self.n)
        out = []
        for d in (-1, 1):
            s, _ = self.book.view_by_index(idx + d, self.n)
            out.append(None if s == start else self.build_view(s))
        return out[0], out[1]

    def frame_inputs(self, view: dict):
        """Background image path + cover bytes used to render a cast frame."""
        bg = None
        url = (view.get("page") or {}).get("url") or view.get("fallback_image") or ""
        if url.startswith("/images/"):
            bg = self.images.dir / url.split("/images/", 1)[1].split("?", 1)[0]
        cover = None
        if (bg is None or not bg.exists()) and view.get("book"):
            got = self.library.cover_bytes(view["book"]["id"])
            cover = got[0] if got and got[1] != "image/svg+xml" else None
        return bg, cover

    # ------------------------------------------------------------------ pub/sub
    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=8)
        self.subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self.subscribers.discard(q)

    def broadcast(self) -> None:
        """Coalesce several updates within a few ms into one message."""
        if self._broadcast_handle is None:
            loop = asyncio.get_running_loop()
            self._broadcast_handle = loop.call_later(0.02, self._do_broadcast)

    def _do_broadcast(self) -> None:
        self._broadcast_handle = None
        self.seq += 1
        view = self.build_view()
        msg = json.dumps(view, ensure_ascii=False)
        for q in list(self.subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            q.put_nowait(msg)
        if self.cast:
            self.cast.on_view(view)
