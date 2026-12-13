"""HTTP API + static web UI + server-sent events."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .cast import CastManager
from .config import WEB_DIR, Config, lan_ip
from .imagegen import ImageService
from .library import Library
from .prompts import PromptWriter
from .reader import Reader
from .render import render_frame
from .translate import Cache, TranslationService

log = logging.getLogger("castreader.server")


class App:
    """Holds the services; created inside the FastAPI lifespan (needs a running event loop)."""

    def __init__(self, config: Config, port: int):
        self.config = config
        self.io_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="io")
        self.translate_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="translate")
        self.gpu_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gpu")
        self.cache = Cache(config.data_dir / "cache.sqlite")
        self.library = Library(config)
        self.translator = TranslationService(config, self.cache, self.translate_pool)
        self.prompts = PromptWriter(config, self.cache, self.translator, self.gpu_pool)
        self.images = ImageService(config, self.cache, self.prompts, self.gpu_pool, self._on_image)
        self.reader = Reader(config, self.library, self.translator, self.images, self.io_pool)
        self.cast = CastManager(config, port, self._render_frame, self.reader.broadcast,
                                self.reader.neighbour_views,
                                lambda action: asyncio.create_task(self.reader.nav(action)))
        self.reader.cast = self.cast

    def _on_image(self, book_id: str, page: int) -> None:
        self.reader.on_image_event(book_id, page)

    def _render_frame(self, view: dict) -> bytes:
        bg, cover = self.reader.frame_inputs(view)
        cfg = self.config["cast"]
        return render_frame(view, bg, cover, int(cfg["frame_width"]), int(cfg["frame_height"]))


def create_app(config: Config, port: int) -> FastAPI:
    state: dict[str, App] = {}

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        a = App(config, port)
        state["app"] = a
        loop = asyncio.get_running_loop()
        a.images.start()
        a.cast.start_discovery()
        await loop.run_in_executor(a.io_pool, a.library.scan)
        last = a.library.last_book_id()
        if last and a.library.entry(last):
            asyncio.create_task(a.reader.open(last))
        yield
        await a.cast.stop(notify=False)
        a.cast.shutdown()

    app = FastAPI(title="Lanterna", lifespan=lifespan)

    def A() -> App:
        return state["app"]

    # ------------------------------------------------------------------ pages
    @app.get("/")
    async def index():
        return FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/tv")
    async def tv(request: Request):
        A().cast.note_tv_page(request.url.query)
        return FileResponse(WEB_DIR / "tv.html", headers={"Cache-Control": "no-cache"})

    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

    # ------------------------------------------------------------------ library
    @app.get("/api/library")
    async def library():
        books = await asyncio.get_running_loop().run_in_executor(A().io_pool, A().library.scan)
        for b in books:
            b["cover_url"] = f"/api/books/{b['id']}/cover" if b.get("cover") else None
            b.pop("mtime", None)
        books.sort(key=lambda b: (-b.get("last_read", 0), b["title"].lower()))
        current = A().reader.book.id if A().reader.book else None
        return {"books": books, "current": current}

    @app.post("/api/library/upload")
    async def upload(file: UploadFile):
        name = Path(file.filename or "book.epub").name
        if not name.lower().endswith(".epub"):
            raise HTTPException(400, "Only .epub files are supported")
        name = re.sub(r"[^\w\-. ()\[\]']+", "_", name)
        dest = A().library.upload_dir / name
        data = await file.read()
        dest.write_bytes(data)
        await asyncio.get_running_loop().run_in_executor(A().io_pool, A().library.scan)
        return {"ok": True}

    @app.get("/api/books/{book_id}/cover")
    async def cover(book_id: str, blur: int = 0):
        loop = asyncio.get_running_loop()
        got = await loop.run_in_executor(A().io_pool, A().library.cover_bytes, book_id)
        if not got:
            raise HTTPException(404)
        if blur:  # pre-blurred, darkened backdrop: TV browsers render CSS blur badly
            def make() -> bytes:
                import io
                from PIL import Image, ImageEnhance, ImageFilter, ImageOps
                im = ImageOps.fit(Image.open(io.BytesIO(got[0])).convert("RGB"), (640, 360))
                im = ImageEnhance.Brightness(im.filter(ImageFilter.GaussianBlur(14))).enhance(0.55)
                out = io.BytesIO(); im.save(out, "JPEG", quality=85); return out.getvalue()
            return Response(await loop.run_in_executor(A().io_pool, make), media_type="image/jpeg",
                            headers={"Cache-Control": "max-age=86400"})
        return Response(got[0], media_type=got[1], headers={"Cache-Control": "max-age=86400"})

    # ------------------------------------------------------------------ reading
    @app.post("/api/open")
    async def open_book(body: dict):
        await A().reader.open(str(body.get("book_id", "")))
        return {"ok": A().reader.error is None, "error": A().reader.error}

    @app.post("/api/nav")
    async def nav(body: dict):
        try:
            await A().reader.nav(str(body.get("action")), body.get("value"))
        except (ValueError, TypeError, IndexError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"ok": True}

    @app.post("/api/settings")
    async def settings(body: dict):
        await A().reader.update_settings(body)
        return {"ok": True}

    @app.post("/api/image/regenerate")
    async def regenerate():
        A().reader.regenerate_image()
        return {"ok": True}

    @app.get("/api/state")
    async def get_state():
        return JSONResponse(A().reader.build_view())

    @app.post("/api/client-log")
    async def client_log(body: dict, request: Request):
        log.info("TV page (%s): %s", request.client.host if request.client else "?", str(body.get("msg", ""))[:300])
        return {"ok": True}

    @app.get("/api/info")
    async def info():
        public = (config["server"].get("public_url") or "").rstrip("/")
        return {"lan_url": public or f"http://{lan_ip()}:{port}"}

    @app.get("/api/toc")
    async def toc():
        book = A().reader.book
        if not book:
            return {"chapters": []}
        return {"chapters": book.toc(), "total": book.total}

    @app.get("/api/events")
    async def events(request: Request):
        reader = A().reader
        q = reader.subscribe()

        async def stream():
            try:
                yield "retry: 2000\n\n"
                yield f"data: {json.dumps(reader.build_view(), ensure_ascii=False)}\n\n"
                while True:
                    try:
                        msg = await asyncio.wait_for(q.get(), timeout=15)
                    except asyncio.TimeoutError:
                        if await request.is_disconnected():
                            break
                        yield ": ping\n\n"
                        continue
                    yield f"data: {msg}\n\n"
            finally:
                reader.unsubscribe(q)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ------------------------------------------------------------------ images
    @app.get("/images/{name}")
    async def image(name: str):
        if not re.fullmatch(r"[0-9a-f]{20}\.jpg", name):
            raise HTTPException(404)
        path = A().images.dir / name
        if not path.exists():
            raise HTTPException(404)
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "max-age=31536000"})

    @app.get("/frames/{name}")
    async def frame(name: str):
        data = A().cast.frame(name.removesuffix(".jpg"))
        if data is None:
            raise HTTPException(404)
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    @app.get("/api/frame/preview.jpg")
    async def frame_preview():
        """The exact frame image-mode casting would send right now (handy for checking the layout)."""
        view = A().reader.build_view()
        if not view.get("book"):
            raise HTTPException(404, "No book open")
        data = await asyncio.get_running_loop().run_in_executor(A().io_pool, A()._render_frame, view)
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    # ------------------------------------------------------------------ cast
    @app.get("/api/cast/devices")
    async def cast_devices():
        return {"devices": A().cast.devices(), "status": A().cast.status()}

    @app.post("/api/cast/start")
    async def cast_start(body: dict):
        mode = body.get("mode") or config["cast"]["mode"]
        if mode != config["cast"]["mode"]:
            config.set_runtime("cast", "mode", mode if mode in ("image", "live") else "image")
        await A().cast.start(str(body.get("uuid", "")), mode, A().reader.build_view())
        return A().cast.status()

    @app.post("/api/cast/stop")
    async def cast_stop():
        await A().cast.stop()
        return A().cast.status()

    return app
