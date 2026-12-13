"""Background art: one generated image per page, made by a cheap local text-to-image model.

Backends:
  diffusers - runs the model in-process (default: SDXL-Turbo on GPU, SD-Turbo on CPU; 1-4 steps)
  a1111     - an AUTOMATIC1111 / Forge WebUI started with --api
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import itertools
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

import httpx
from PIL import Image

from .config import Config
from .prompts import PromptWriter
from .translate import Cache

log = logging.getLogger("castreader.images")


class DiffusersBackend:
    def __init__(self, config: Config):
        self.config = config
        self.pipe = None
        self.device = None
        self.model_id = None
        self.status = "idle"
        self.error: str | None = None

    def resolve_model(self) -> str:
        model = self.config["images"]["model"]
        if model != "auto":
            return model
        try:
            import torch

            gpu = torch.cuda.is_available()
        except ImportError:
            gpu = False
        return "stabilityai/sdxl-turbo" if gpu else "stabilityai/sd-turbo"

    def _load(self) -> None:
        import torch
        from diffusers import AutoPipelineForText2Image

        want = self.config["images"].get("device", "auto")
        self.device = "cuda" if (want in ("auto", "cuda") and torch.cuda.is_available()) else "cpu"
        dtype = torch.float16 if self.device == "cuda" else torch.float32
        self.model_id = self.resolve_model()
        self.status = "loading"
        log.info("Loading image model %s on %s (first run downloads it)", self.model_id, self.device)
        try:
            pipe = AutoPipelineForText2Image.from_pretrained(self.model_id, torch_dtype=dtype, variant="fp16")
        except (OSError, ValueError):
            pipe = AutoPipelineForText2Image.from_pretrained(self.model_id, torch_dtype=dtype)
        if self.device == "cuda" and "xl" in type(pipe).__name__.lower() and getattr(pipe.vae.config, "force_upcast", False):
            # SDXL's VAE overflows in fp16 and is normally upcast to fp32 (slow, ~2 GB more VRAM).
            # This fine-tuned VAE is fp16-safe.
            try:
                from diffusers import AutoencoderKL

                pipe.vae = AutoencoderKL.from_pretrained("madebyollin/sdxl-vae-fp16-fix", torch_dtype=dtype)
            except Exception as exc:  # noqa: BLE001 - keep the original VAE
                log.info("fp16 VAE unavailable (%s); using the default VAE", exc)
        pipe = pipe.to(self.device)
        pipe.set_progress_bar_config(disable=True)
        self.pipe = pipe
        self.status = "ready"

    def unload(self) -> None:
        if self.pipe is None:
            return
        import gc

        import torch

        self.pipe = None
        self.status = "idle"
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()

    def generate(self, prompt: str, negative: str, seed: int, width: int, height: int,
                 steps: int, guidance: float) -> Image.Image:
        import torch

        if self.pipe is None:
            try:
                self._load()
            except Exception as exc:
                self.status = "error"
                self.error = str(exc)
                raise
        kwargs = dict(prompt=prompt, num_inference_steps=steps, guidance_scale=guidance,
                      width=width, height=height,
                      generator=torch.Generator(device="cpu").manual_seed(seed))
        if guidance > 1.0 and negative:
            kwargs["negative_prompt"] = negative
        try:
            with torch.inference_mode():
                return self.pipe(**kwargs).images[0]
        finally:
            if self.device == "cuda":
                torch.cuda.empty_cache()  # give cached VRAM back to the desktop / other apps


class A1111Backend:
    def __init__(self, config: Config):
        self.config = config
        self.status = "ready"
        self.error = None
        self.model_id = "a1111"

    async def generate_async(self, prompt: str, negative: str, seed: int, width: int, height: int,
                             steps: int, guidance: float) -> Image.Image:
        url = self.config["images"]["a1111_url"].rstrip("/") + "/sdapi/v1/txt2img"
        payload = {"prompt": prompt, "negative_prompt": negative, "seed": seed, "width": width, "height": height,
                   "steps": steps, "cfg_scale": max(guidance, 1.0)}
        async with httpx.AsyncClient(timeout=300) as client:
            r = await client.post(url, json=payload)
            r.raise_for_status()
            data = base64.b64decode(r.json()["images"][0])
        return Image.open(io.BytesIO(data)).convert("RGB")


class ImageService:
    def __init__(self, config: Config, cache: Cache, prompts: PromptWriter, executor: ThreadPoolExecutor,
                 notify: Callable[[str, int], None]):
        self.config = config
        self.cache = cache
        self.prompts = prompts
        self.executor = executor
        self.notify = notify
        self.dir = config.data_dir / "images"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.diffusers = DiffusersBackend(config)
        self.a1111 = A1111Backend(config)
        self.queue: asyncio.PriorityQueue = asyncio.PriorityQueue()
        self._seq = itertools.count()
        self.pending: dict[str, int] = {}  # key -> page
        self.wanted: set[str] = set()
        self.generating: str | None = None
        self.errors: dict[str, tuple[str, float]] = {}  # key -> (message, when)
        self.last_error: str | None = None
        self.last_seconds: float | None = None
        self.last_used = time.monotonic()
        self._task: asyncio.Task | None = None
        self._idle_task: asyncio.Task | None = None

    # ------------------------------------------------------------------ helpers
    @property
    def enabled(self) -> bool:
        cfg = self.config["images"]
        return bool(cfg["enabled"]) and cfg["provider"] != "off"

    def backend_status(self) -> dict:
        cfg = self.config["images"]
        if cfg["provider"] == "a1111":
            return {"provider": "a1111", "status": "ready", "model": cfg["a1111_url"]}
        b = self.diffusers
        return {"provider": "diffusers", "status": b.status, "model": b.model_id or b.resolve_model(),
                "device": b.device, "error": b.error}

    def key(self, book, page: int) -> str:
        cfg = self.config["images"]
        model = cfg["provider"] + ":" + (cfg["model"] if cfg["provider"] == "diffusers" else cfg["a1111_url"])
        raw = f"{model}|{cfg['style']}|{cfg['width']}x{cfg['height']}|{cfg['steps']}|{book.title}|{book.page_text(page)}"
        return hashlib.sha1(raw.encode()).hexdigest()[:20]

    def path(self, key: str) -> Path:
        return self.dir / f"{key}.jpg"

    def info(self, book, page: int) -> dict:
        """Status of a page image for the view payload."""
        if not self.enabled:
            return {"status": "off", "url": None, "prompt": None}
        key = self.key(book, page)
        p = self.path(key)
        prompt = self.cache.kv_get(f"imgprompt:{key}")
        if p.exists():
            return {"status": "ready", "url": f"/images/{key}.jpg?v={int(p.stat().st_mtime)}", "prompt": prompt}
        if self.generating == key:
            status = "loading-model" if self.diffusers.status == "loading" else "generating"
            return {"status": status, "url": None, "prompt": prompt}
        if self._recent_error(key):
            return {"status": "error", "url": None, "prompt": prompt, "error": self.errors[key][0]}
        if key in self.pending:
            return {"status": "queued", "url": None, "prompt": prompt}
        return {"status": "none", "url": None, "prompt": prompt}

    # ------------------------------------------------------------------ queue
    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._worker())
            self._idle_task = asyncio.create_task(self._idle_unloader())

    async def _idle_unloader(self) -> None:
        """Free GPU memory when nobody has needed a picture for a while; models reload on demand."""
        while True:
            await asyncio.sleep(60)
            minutes = float(self.config["images"].get("unload_after_min", 10) or 0)
            loaded = self.diffusers.pipe is not None or self.prompts.local.model is not None
            if not minutes or not loaded or self.generating or self.pending:
                continue
            if time.monotonic() - self.last_used > minutes * 60:
                log.info("Idle for %g min: unloading the image models to free GPU memory", minutes)
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(self.executor, self.diffusers.unload)
                await loop.run_in_executor(self.executor, self.prompts.local.unload)

    def request_pages(self, book, pages: list[int]) -> None:
        """Ask for these pages (first = most urgent). Anything else still queued is dropped."""
        if not self.enabled:
            return
        keys = []
        for prio, page in enumerate(pages):
            if page < 0 or page >= len(book.pages):
                continue
            key = self.key(book, page)
            keys.append(key)
            if self.path(key).exists() or self._recent_error(key):
                continue
            if key not in self.pending:
                self.pending[key] = page
                self.queue.put_nowait((prio, next(self._seq), key, book, page))
        self.wanted = set(keys)

    def regenerate(self, book, page: int) -> None:
        key = self.key(book, page)
        seed_key = f"seed:{key}"
        seed = int(self.cache.kv_get(seed_key) or self._default_seed(key)) + 1
        self.cache.kv_set(seed_key, str(seed))
        self.path(key).unlink(missing_ok=True)
        self.errors.pop(key, None)
        self.pending.pop(key, None)
        self.request_pages(book, [page])

    def _recent_error(self, key: str) -> bool:
        err = self.errors.get(key)
        return err is not None and time.monotonic() - err[1] < 120

    @staticmethod
    def _default_seed(key: str) -> int:
        return int(key[:8], 16)

    async def _worker(self) -> None:
        while True:
            _prio, _seq, key, book, page = await self.queue.get()
            if key not in self.pending or self.pending.get(key) != page:
                continue
            if key not in self.wanted or self.path(key).exists():
                self.pending.pop(key, None)
                continue
            self.generating = key
            self.last_used = time.monotonic()
            self.notify(book.id, page)
            try:
                await self._generate(book, page, key)
                self.errors.pop(key, None)
                self.last_error = None
            except Exception as exc:  # noqa: BLE001 - report in UI, keep worker alive
                log.exception("Image generation failed")
                self.errors[key] = (str(exc)[:300], time.monotonic())
                self.last_error = str(exc)[:300]
            finally:
                self.generating = None
                self.last_used = time.monotonic()
                self.pending.pop(key, None)
                self.notify(book.id, page)

    async def _generate(self, book, page: int, key: str) -> None:
        cfg = self.config["images"]
        scene = await self.prompts.make_prompt(book, page)
        prompt = f"{scene}, {cfg['style']}" if cfg["style"] else scene
        self.cache.kv_set(f"imgprompt:{key}", scene)
        self.notify(book.id, page)
        seed = int(self.cache.kv_get(f"seed:{key}") or self._default_seed(key))
        args = (prompt, cfg["negative"], seed, int(cfg["width"]), int(cfg["height"]), int(cfg["steps"]),
                float(cfg["guidance"]))
        t0 = time.monotonic()
        if cfg["provider"] == "a1111":
            img = await self.a1111.generate_async(*args)
        else:
            loop = asyncio.get_running_loop()
            img = await loop.run_in_executor(self.executor, self.diffusers.generate, *args)
        self.last_seconds = round(time.monotonic() - t0, 2)
        log.info("Generated page %d image in %.1fs: %s", page, self.last_seconds, scene)
        tmp = self.path(key).with_suffix(".tmp")
        img.convert("RGB").save(tmp, "JPEG", quality=90)
        tmp.replace(self.path(key))
