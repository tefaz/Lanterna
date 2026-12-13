"""Sentence translation with a persistent cache.

Providers:
  google  - Google Translate's free web endpoint (no key, needs internet, best quality/speed)
  marian  - Helsinki-NLP OPUS-MT models via transformers (offline, runs on GPU or CPU)
  ollama  - any local LLM served by Ollama (offline, slower, good with context)
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from .config import Config
from .sentences import lang_name

log = logging.getLogger("castreader.translate")


class TranslationError(RuntimeError):
    pass


class Cache:
    """SQLite store for translations, image prompts and other small key/value data."""

    def __init__(self, path: Path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.Lock()
        with self.lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            # Keyed by a hash of the source sentence, so re-parsing a book can never mismatch translations.
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS tr2 (h TEXT, lang TEXT, provider TEXT, text TEXT,"
                " PRIMARY KEY (h, lang, provider))"
            )
            self.db.execute("CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT)")
            self.db.commit()

    def get_translations(self, hashes: list[str], lang: str, provider: str) -> dict[str, str]:
        if not hashes:
            return {}
        marks = ",".join("?" * len(hashes))
        with self.lock:
            rows = self.db.execute(
                f"SELECT h, text FROM tr2 WHERE lang=? AND provider=? AND h IN ({marks})",
                (lang, provider, *hashes),
            ).fetchall()
        return dict(rows)

    def put_translations(self, items: dict[str, str], lang: str, provider: str) -> None:
        with self.lock:
            self.db.executemany(
                "INSERT OR REPLACE INTO tr2 VALUES (?,?,?,?)",
                [(h, lang, provider, t) for h, t in items.items()],
            )
            self.db.commit()

    def kv_get(self, key: str) -> str | None:
        with self.lock:
            row = self.db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def kv_set(self, key: str, value: str) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (key, value))
            self.db.commit()


# --------------------------------------------------------------------------- providers


class GoogleProvider:
    name = "google"
    URL = "https://translate.googleapis.com/translate_a/single"

    BLOCK_SECONDS = 600

    def __init__(self):
        self.client = httpx.AsyncClient(timeout=20, headers={"User-Agent": "Mozilla/5.0"})
        self.sem = asyncio.Semaphore(3)
        self.blocked_until = 0.0

    def _blocked(self) -> None:
        self.blocked_until = time.monotonic() + self.BLOCK_SECONDS
        raise TranslationError("Google Translate is rate-limiting this PC for a while")

    async def _call(self, text: str, src: str, tgt: str) -> str:
        if time.monotonic() < self.blocked_until:
            raise TranslationError("Google Translate is rate-limiting this PC for a while")
        async with self.sem:
            for attempt in range(3):
                try:
                    r = await self.client.post(
                        self.URL, params={"client": "gtx", "sl": src or "auto", "tl": tgt, "dt": "t"},
                        data={"q": text},
                    )
                except httpx.HTTPError as exc:
                    if attempt == 2:
                        raise TranslationError(f"Google Translate unreachable: {exc}") from exc
                    await asyncio.sleep(1 + attempt)
                    continue
                if r.status_code == 429 or (r.is_redirect and "sorry" in r.headers.get("location", "")):
                    self._blocked()
                if r.status_code >= 500 and attempt < 2:
                    await asyncio.sleep(1 + attempt)
                    continue
                if r.status_code != 200:
                    raise TranslationError(f"Google Translate answered HTTP {r.status_code}")
                data = r.json()
                return "".join(seg[0] for seg in (data[0] or []) if seg and seg[0])
        raise TranslationError("Google Translate failed")

    async def translate(self, texts: list[str], src: str, tgt: str, context: list[str]) -> list[str]:
        clean = [t.replace("\n", " ") for t in texts]
        joined = await self._call("\n".join(clean), src, tgt)
        lines = [line.strip() for line in joined.split("\n")]
        if len(lines) == len(texts) and all(lines):
            return lines
        # Alignment lost: translate one by one.
        return list(await asyncio.gather(*(self._call(t, src, tgt) for t in clean)))


class MarianProvider:
    name = "marian"

    def __init__(self, config: Config, executor: ThreadPoolExecutor):
        self.config = config
        self.executor = executor
        self.models: dict[str, tuple] = {}
        self.missing: set[str] = set()
        self.device = None

    def _device(self):
        if self.device is None:
            import torch

            want = self.config["translation"].get("device", "auto")
            self.device = "cuda" if (want in ("auto", "cuda") and torch.cuda.is_available()) else "cpu"
        return self.device

    def _load(self, name: str):
        if name in self.models:
            return name
        if name in self.missing:
            return None
        try:
            from transformers import MarianMTModel, MarianTokenizer

            log.info("Loading translation model %s", name)
            tok = MarianTokenizer.from_pretrained(name)
            model = MarianMTModel.from_pretrained(name).to(self._device()).eval()
            self.models[name] = (tok, model)
            return name
        except ImportError as exc:
            raise TranslationError("transformers/torch not installed (run setup.sh with AI extras)") from exc
        except Exception as exc:  # noqa: BLE001 - model does not exist or failed to load
            log.info("Translation model %s unavailable: %s", name, exc)
            self.missing.add(name)
            return None

    def _route(self, src: str, tgt: str) -> list[str]:
        base = "Helsinki-NLP/opus-mt-"
        direct = self._load(f"{base}{src}-{tgt}")
        if direct:
            return [direct]
        if tgt == "en":
            m = self._load(f"{base}mul-en")
            if m:
                return [m]
        if src != "en" and tgt != "en":
            first = self._load(f"{base}{src}-en") or self._load(f"{base}mul-en")
            second = self._load(f"{base}en-{tgt}")
            if first and second:
                return [first, second]
        raise TranslationError(f"No offline OPUS-MT model for {src}→{tgt}")

    def _run(self, name: str, texts: list[str]) -> list[str]:
        import torch

        tok, model = self.models[name]
        out: list[str] = []
        for i in range(0, len(texts), 16):
            batch = tok(texts[i:i + 16], return_tensors="pt", padding=True, truncation=True, max_length=512)
            batch = {k: v.to(self._device()) for k, v in batch.items()}
            with torch.inference_mode():
                gen = model.generate(**batch, num_beams=4)
            out.extend(tok.batch_decode(gen, skip_special_tokens=True))
        return out

    def _translate_sync(self, texts: list[str], src: str, tgt: str) -> list[str]:
        for name in self._route(src, tgt):
            texts = self._run(name, texts)
        return texts

    async def translate(self, texts: list[str], src: str, tgt: str, context: list[str]) -> list[str]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self.executor, self._translate_sync, texts, src, tgt)


class OllamaProvider:
    name = "ollama"

    def __init__(self, config: Config):
        self.config = config
        self.client = httpx.AsyncClient(timeout=300)

    async def translate(self, texts: list[str], src: str, tgt: str, context: list[str]) -> list[str]:
        cfg = self.config["translation"]
        system = (
            f"You are a literary translator. Translate each sentence from {lang_name(src)} into natural, "
            f"fluent {lang_name(tgt)}, keeping tone, names and meaning. Translate every sentence separately "
            "and return exactly as many translations as there are sentences, in the same order."
        )
        user = json.dumps({"context_before": context[-3:], "sentences": texts}, ensure_ascii=False)
        payload = {
            "model": cfg["ollama_model"],
            "stream": False,
            "options": {"temperature": 0.2},
            "format": {
                "type": "object",
                "properties": {"translations": {"type": "array", "items": {"type": "string"}}},
                "required": ["translations"],
            },
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        }
        try:
            r = await self.client.post(cfg["ollama_url"].rstrip("/") + "/api/chat", json=payload)
            r.raise_for_status()
            result = json.loads(r.json()["message"]["content"])["translations"]
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            raise TranslationError(f"Ollama translation failed: {exc}") from exc
        if len(result) != len(texts):
            if len(texts) == 1:
                return [" ".join(result)]
            parts = []
            for t in texts:  # retry one by one to keep alignment
                parts.extend(await self.translate([t], src, tgt, context))
            return parts
        return [str(x).strip() for x in result]


# --------------------------------------------------------------------------- service


class TranslationService:
    def __init__(self, config: Config, cache: Cache, executor: ThreadPoolExecutor):
        self.config = config
        self.cache = cache
        self.providers = {
            "google": GoogleProvider(),
            "marian": MarianProvider(config, executor),
            "ollama": OllamaProvider(config),
        }
        self.inflight: dict[tuple, asyncio.Future] = {}
        self.failed_at: dict[tuple, float] = {}
        self.last_error: str | None = None

    @property
    def provider(self) -> str:
        return self.config["translation"]["provider"]

    def _chain(self) -> list[str]:
        chain = [self.provider]
        fb = self.config["translation"].get("fallback") or ""
        if fb and fb != self.provider and fb in self.providers:
            chain.append(fb)
        return [p for p in chain if p in self.providers]

    @staticmethod
    def sentence_hash(book, i: int) -> str:
        return hashlib.sha1(f"{book.language}|{book.sentences[i]}".encode()).hexdigest()[:20]

    def cached(self, book, idxs: list[int], lang: str) -> dict[int, str]:
        if self.provider == "off":
            return {}
        by_hash: dict[str, list[int]] = {}
        for i in idxs:
            by_hash.setdefault(self.sentence_hash(book, i), []).append(i)
        found: dict[int, str] = {}
        for prov in self._chain():
            missing = [h for h, ii in by_hash.items() if ii[0] not in found]
            if not missing:
                break
            for h, text in self.cache.get_translations(missing, lang, prov).items():
                for i in by_hash[h]:
                    found[i] = text
        return found

    def is_failed(self, book_id: str, idx: int, lang: str) -> bool:
        t = self.failed_at.get((book_id, idx, lang, self.provider))
        return t is not None and time.monotonic() - t < 30

    async def ensure(self, book, idxs: list[int], lang: str) -> bool:
        """Translate the sentences that are not cached yet. Returns True if new translations may be available."""
        if self.provider == "off" or not idxs or lang == book.language:
            return False
        stored = False
        for _ in range(4):
            have = self.cached(book, idxs, lang)
            waits, todo = [], []
            for i in idxs:
                if i in have:
                    continue
                key = (book.id, i, lang, self.provider)
                if key in self.inflight:
                    waits.append(self.inflight[key])
                elif not self.is_failed(book.id, i, lang):
                    todo.append(i)
            if todo:
                stored |= await self._translate_batch(book, todo, lang)
            if not waits:
                return stored
            # Someone else is translating these; if that task gets cancelled we retry in the next round.
            await asyncio.gather(*waits, return_exceptions=True)
            stored = True
        return stored

    async def _translate_batch(self, book, todo: list[int], lang: str) -> bool:
        loop = asyncio.get_running_loop()
        provider_key = self.provider
        futs = {}
        for i in todo:
            fut = loop.create_future()
            self.inflight[(book.id, i, lang, provider_key)] = fut
            futs[i] = fut
        try:
            texts = [book.sentences[i] for i in todo]
            context = book.sentences[max(0, todo[0] - 3):todo[0]]
            result, used, errors = None, None, []
            for prov in self._chain():
                try:
                    result = await self.providers[prov].translate(texts, book.language, lang, context)
                    used = prov
                    break
                except Exception as exc:  # noqa: BLE001 - try the fallback provider
                    errors.append(f"{prov}: {exc}")
                    log.warning("Translation via %s failed: %s", prov, exc)
            if result is None:
                raise TranslationError("; ".join(errors))
            self.cache.put_translations({self.sentence_hash(book, i): t for i, t in zip(todo, result)}, lang, used)
            names = {"google": "Google Translate", "marian": "offline OPUS-MT", "ollama": "Ollama"}
            self.last_error = None if used == provider_key else (
                f"{errors[0].split(': ', 1)[-1][:160]} – using {names.get(used, used)} instead")
            return True
        except TranslationError as exc:
            self.last_error = str(exc)
            now = time.monotonic()
            for i in todo:
                self.failed_at[(book.id, i, lang, provider_key)] = now
            return False
        finally:
            for i, fut in futs.items():
                self.inflight.pop((book.id, i, lang, provider_key), None)
                if not fut.done():
                    fut.set_result(None)
