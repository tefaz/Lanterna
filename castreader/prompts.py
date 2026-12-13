"""Turn "book title + the whole text of a page" into a short visual prompt for the image model.

Image models only read ~75 tokens, so a page (~260 words, any language) has to be condensed first:
  ollama    - a local LLM served by Ollama
  local     - a small instruct LLM run in-process with transformers (default Qwen2.5-1.5B-Instruct)
  heuristic - no LLM: picks the most descriptive sentences of the page, translated to English
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor

import httpx

from .config import Config
from .translate import Cache, TranslationService

log = logging.getLogger("castreader.prompts")

SYSTEM_PROMPT = (
    "You write prompts for an AI image generator that paints one illustration per page of a novel. "
    "Read the page (it can be in any language) and describe ONE striking visual scene from it, in English: "
    "the setting, the characters' looks and clothing, what they do, the light, weather and mood. "
    "Use concrete visual nouns and adjectives. Never use character names (describe them instead), "
    "never mention text, letters, books or pages. "
    "Reply with a single comma-separated image prompt of at most 40 words and nothing else."
)

_QUOTE_START = re.compile(r"^[»«\"“”„‚‘’›‹'\-–—]")


def _clean_llm_output(text: str, max_words: int = 42) -> str:
    """Tidy an LLM answer and keep it short: image models only read ~77 tokens (style is appended)."""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    text = re.sub(r"^(image\s+)?prompt\s*:\s*", "", text, flags=re.I)
    text = text.strip().strip('"“”\'`').replace("\n", ", ")
    words = text.split()
    if len(words) > max_words:
        cut = " ".join(words[:max_words])
        # End at the last sentence or clause boundary, if that keeps most of the description.
        stop = max(cut.rfind(". "), cut.rfind(", "), cut.rfind("; "))
        text = cut[:stop] if stop > len(cut) * 0.5 else cut
    return text.rstrip(",;. ")


class LocalLLM:
    """A small chat model run with transformers (lazy-loaded on first use)."""

    def __init__(self, name: str):
        self.name = name
        self.model = None
        self.tok = None
        self.status = "idle"

    def unload(self) -> None:
        if self.model is None:
            return
        import gc

        import torch

        self.model = None
        self.tok = None
        self.status = "idle"
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()

    def generate(self, system: str, user: str, max_new_tokens: int = 75) -> str:
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer

        if self.model is None:
            self.status = "loading"
            device = "cuda" if torch.cuda.is_available() else "cpu"
            dtype = torch.float16 if device == "cuda" else torch.float32
            self.tok = AutoTokenizer.from_pretrained(self.name)
            self.model = AutoModelForCausalLM.from_pretrained(self.name, dtype=dtype).to(device).eval()
            self.status = "ready"
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        prompt = self.tok.apply_chat_template(messages, add_generation_prompt=True, tokenize=False)
        inputs = self.tok(prompt, return_tensors="pt").to(self.model.device)
        with torch.inference_mode():
            out = self.model.generate(
                **inputs, max_new_tokens=max_new_tokens, do_sample=False,
                pad_token_id=self.tok.eos_token_id, repetition_penalty=1.1,
            )
        text = self.tok.decode(out[0][inputs["input_ids"].shape[1]:], skip_special_tokens=True)
        if self.model.device.type == "cuda":
            torch.cuda.empty_cache()
        return text


class PromptWriter:
    def __init__(self, config: Config, cache: Cache, translator: TranslationService, executor: ThreadPoolExecutor):
        self.config = config
        self.cache = cache
        self.translator = translator
        self.executor = executor
        self.client = httpx.AsyncClient(timeout=120)
        self.local = LocalLLM(config["images"]["prompt_llm"])
        self._ollama_ok: tuple[float, bool] = (0.0, False)
        self.last_mode = ""

    def _ollama_model(self) -> str:
        return self.config["images"].get("ollama_prompt_model") or self.config["translation"]["ollama_model"]

    async def _ollama_available(self) -> bool:
        checked, ok = self._ollama_ok
        if time.monotonic() - checked < 60:
            return ok
        ok = False
        try:
            r = await self.client.get(self.config["translation"]["ollama_url"].rstrip("/") + "/api/tags", timeout=2)
            names = {m["name"] for m in r.json().get("models", [])}
            want = self._ollama_model()
            ok = want in names or f"{want}:latest" in names
        except (httpx.HTTPError, ValueError, KeyError):
            ok = False
        self._ollama_ok = (time.monotonic(), ok)
        return ok

    @staticmethod
    def _local_available() -> bool:
        try:
            import torch  # noqa: F401
            import transformers  # noqa: F401
        except ImportError:
            return False
        return True

    async def mode(self) -> str:
        want = self.config["images"]["prompt_writer"]
        if want != "auto":
            return want
        if await self._ollama_available():
            return "ollama"
        if self._local_available():
            return "local"
        return "heuristic"

    async def make_prompt(self, book, page: int) -> str:
        """Return the scene description (style is appended by the image service)."""
        page_text = book.page_text(page)
        chapter = book.chapters[book.pages[page][2]]["title"]
        mode = await self.mode()
        self.last_mode = mode
        key = "prompt:" + hashlib.sha1(f"{mode}|{book.title}|{page_text}".encode()).hexdigest()
        cached = self.cache.kv_get(key)
        if cached:
            return cached
        user = f"Novel: {book.title}" + (f" by {book.author}" if book.author else "") + f"\nChapter: {chapter}\n\nPage:\n{page_text}\n\nWrite the image prompt in English."
        scene = ""
        try:
            if mode == "ollama":
                r = await self.client.post(
                    self.config["translation"]["ollama_url"].rstrip("/") + "/api/chat",
                    json={"model": self._ollama_model(), "stream": False, "options": {"temperature": 0.4},
                          "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}]},
                )
                r.raise_for_status()
                scene = _clean_llm_output(r.json()["message"]["content"])
            elif mode == "local":
                loop = asyncio.get_running_loop()
                raw = await loop.run_in_executor(self.executor, self.local.generate, SYSTEM_PROMPT, user)
                scene = _clean_llm_output(raw)
        except Exception as exc:  # noqa: BLE001 - fall back to the heuristic
            log.warning("Prompt writer %s failed, using heuristic: %s", mode, exc)
            scene = ""
        if len(scene.split()) < 4:
            scene = await self._heuristic(book, page)
        self.cache.kv_set(key, scene)
        return scene

    async def _heuristic(self, book, page: int) -> str:
        start, end, _ = book.pages[page]
        idxs = list(range(start, end))
        texts = dict(zip(idxs, (book.sentences[i] for i in idxs)))
        if book.language != "en":
            await self.translator.ensure(book, idxs, "en")
            translated = self.translator.cached(book, idxs, "en")
            if translated:
                texts = translated

        def score(i: int) -> float:
            t = texts.get(i, "")
            n = len(t.split())
            s = min(n, 28) - (12 if _QUOTE_START.match(t) else 0) - (6 if n < 6 else 0)
            return s

        best = sorted(sorted(texts, key=score, reverse=True)[:3])
        scene = " ".join(texts[i] for i in best)
        words = scene.split()
        title = re.sub(r"^.*?\d+\s*-\s*", "", book.title)  # "Mistborn 01 - Kinder des Nebels" -> title part
        return " ".join(words[:50]) + f". A scene from the novel {title}"
