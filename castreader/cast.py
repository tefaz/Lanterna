"""Chromecast output, driven from the server (so any phone/laptop browser can be the remote).

Modes:
  image - every screen is rendered to a 1920x1080 JPEG and shown with Google's built-in
          Default Media Receiver. Works on every Chromecast / Google TV, no registration needed.
  live  - the Chromecast opens this server's /tv page through the community "DashCast" receiver
          and updates itself live (animations, instant page turns). Experimental.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import socket
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from typing import Callable
from uuid import UUID

from .config import Config

log = logging.getLogger("castreader.cast")

APP_MEDIA_RECEIVER = "CC1AD845"
APP_DASHCAST = "84912283"


class _StatusListener:
    def __init__(self, manager: "CastManager"):
        self.manager = manager

    def new_cast_status(self, status) -> None:  # called from pychromecast's thread
        log.info("TV cast status: app=%s %s", status.app_id, status.display_name)
        self.manager._on_cast_status(status)


class _MediaListener:
    def __init__(self, manager: "CastManager"):
        self.manager = manager

    def new_media_status(self, status) -> None:
        self.manager._on_media_status(status)

    def load_media_failed(self, queue_item_id, error_code) -> None:
        pass


class CastManager:
    def __init__(self, config: Config, port: int, render: Callable[[dict], bytes], notify: Callable[[], None],
                 neighbours: Callable[[], tuple] = lambda: (None, None), nav: Callable[[str], None] = lambda a: None):
        self.config = config
        self.port = port
        self.render = render
        self.notify = notify
        self.neighbours = neighbours
        self.nav = nav
        self._queue_urls: dict[str, str] = {}  # url -> 'prev' | 'cur' | 'next'
        self.executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="cast")
        self.loop: asyncio.AbstractEventLoop | None = None
        self.zconf = None
        self.browser = None
        self.available = True
        self.cc = None
        self.device: dict | None = None
        self.mode: str | None = None
        self.state = "idle"  # idle | connecting | casting | error
        self.error: str | None = None
        self.base_url: str | None = None
        self.frames: OrderedDict[str, bytes] = OrderedDict()
        self._latest_view: dict | None = None
        self._wake = asyncio.Event()
        self._pusher: asyncio.Task | None = None
        self._last_hash: str | None = None
        self._pending_since: tuple[int, float] | None = None
        self._started_at = 0.0
        self._fetched: dict[str, float] = {}  # frame digest / "tv" -> when the TV fetched it
        self._check_handle: asyncio.TimerHandle | None = None

    # ------------------------------------------------------------------ discovery
    def start_discovery(self) -> None:
        self.loop = asyncio.get_running_loop()
        try:
            import pychromecast
            import zeroconf
        except ImportError:
            self.available = False
            self.error = "pychromecast not installed"
            return
        try:
            self.zconf = zeroconf.Zeroconf()
            hosts = list(self.config["cast"].get("known_hosts") or []) or None
            self.browser = pychromecast.CastBrowser(
                pychromecast.SimpleCastListener(lambda *_: self._notify_threadsafe(),
                                                lambda *_: self._notify_threadsafe()),
                self.zconf, hosts,
            )
            self.browser.start_discovery()
        except Exception as exc:  # noqa: BLE001
            log.warning("Chromecast discovery failed: %s", exc)
            self.available = False
            self.error = f"Discovery failed: {exc}"

    def shutdown(self) -> None:
        try:
            if self.browser:
                self.browser.stop_discovery()
            if self.zconf:
                self.zconf.close()
        except Exception:  # noqa: BLE001
            pass

    def devices(self) -> list[dict]:
        if not self.browser:
            return []
        out = []
        for uuid, info in list(self.browser.devices.items()):
            if info.cast_type == "audio":
                continue  # speakers cannot show anything
            out.append({"uuid": str(uuid), "name": info.friendly_name or info.host, "model": info.model_name,
                        "host": info.host, "type": info.cast_type})
        return sorted(out, key=lambda d: (d["name"] or "").lower())

    def status(self) -> dict:
        return {"available": self.available, "state": self.state, "mode": self.mode, "device": self.device,
                "error": self.error, "url": self.base_url}

    def _notify_threadsafe(self) -> None:
        if self.loop:
            self.loop.call_soon_threadsafe(self.notify)

    # ------------------------------------------------------------------ helpers
    def _public_base(self, host: str) -> str:
        configured = (self.config["server"].get("public_url") or "").rstrip("/")
        if configured:
            return configured
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((host, 8009))  # no packet is sent; this picks the interface that routes to the TV
            ip = s.getsockname()[0]
        finally:
            s.close()
        return f"http://{ip}:{self.port}"

    def _connect(self, uuid: str):
        import pychromecast

        info = self.browser.devices.get(UUID(uuid)) if self.browser else None
        if info is None:
            raise RuntimeError("Chromecast not found (is it on the same network?)")
        cc = pychromecast.get_chromecast_from_cast_info(info, self.zconf, tries=2, timeout=15)
        cc.wait(timeout=20)
        cc.register_status_listener(_StatusListener(self))
        cc.media_controller.register_status_listener(_MediaListener(self))
        return cc, info

    def _on_cast_status(self, status) -> None:
        if self.state != "casting" or time.monotonic() - self._started_at < 15:
            return
        expected = APP_MEDIA_RECEIVER if self.mode == "image" else APP_DASHCAST
        if status.app_id != expected:
            log.info("Chromecast switched to another app (%s); stopping", status.app_id)
            self.state = "idle"
            self.error = None
            self._notify_threadsafe()

    def _play_queue(self, prev_url: str | None, url: str, next_url: str | None) -> None:
        """Show `url`, with the neighbouring screens queued so the TV remote's ⏮/⏭ can reach them."""
        mc = self.cc.media_controller
        roles = {url: "cur"}
        if not mc.status or mc.status.media_session_id is None or self.cc.app_id != APP_MEDIA_RECEIVER:
            mc.play_media(url, "image/jpeg", stream_type="BUFFERED")
            mc.block_until_active(timeout=15)
        items, start = [], 0
        for u, role in ((prev_url, "prev"), (url, "cur"), (next_url, "next")):
            if not u:
                continue
            if role == "cur":
                start = len(items)
            roles[u] = role
            items.append({"media": {"contentId": u, "contentType": "image/jpeg", "streamType": "BUFFERED",
                                    "metadata": {"metadataType": 4}}, "autoplay": True, "preloadTime": 0})
        self._queue_urls = roles
        mc.send_message({"type": "QUEUE_LOAD", "items": items, "startIndex": start, "repeatMode": "REPEAT_OFF"},
                        inc_session_id=True)

    def _on_media_status(self, status) -> None:  # pychromecast thread
        log.info("TV media status: state=%s idle=%s time=%s item=%s url=%s", status.player_state,
                 status.idle_reason, status.current_time, getattr(status, "current_item_id", None),
                 (status.content_id or "")[-24:])
        role = self._queue_urls.get(getattr(status, "content_id", None) or "")
        if self.state == "casting" and self.mode == "image" and role in ("prev", "next") and self.loop:
            self._queue_urls = {}  # one page turn per press
            self.loop.call_soon_threadsafe(self.nav, role)

    def _start_live(self, url: str) -> None:
        from pychromecast.controllers.dashcast import DashCastController

        dash = DashCastController()
        self.cc.register_handler(dash)
        # DashCast on some receivers (e.g. NVIDIA SHIELD) never answers the load request even though the
        # page loads fine, so don't wait for it: success is the TV fetching /tv (checked by _expect_fetch).
        dash.load_url(url, force=True)

    def _stop(self) -> None:
        if self.cc:
            try:
                self.cc.quit_app()
            except Exception:  # noqa: BLE001
                pass
            try:
                self.cc.disconnect(timeout=5)
            except Exception:  # noqa: BLE001
                pass
        self.cc = None

    # ------------------------------------------------------------------ public API
    async def start(self, uuid: str, mode: str, view: dict) -> None:
        loop = asyncio.get_running_loop()
        await self.stop(notify=False)
        self.mode = mode if mode in ("image", "live") else "image"
        self.state, self.error = "connecting", None
        self.notify()
        try:
            cc, info = await loop.run_in_executor(self.executor, self._connect, uuid)
            self.cc = cc
            self.device = {"uuid": uuid, "name": info.friendly_name, "host": info.host}
            self.base_url = self._public_base(info.host)
            self._started_at = time.monotonic()
            if self.mode == "live":
                await loop.run_in_executor(self.executor, self._start_live, f"{self.base_url}/tv?cast=1")
                self.state = "casting"
                self._expect_fetch("tv", 15)
            else:
                self.state = "casting"
                self._last_hash = None
                self._pending_since = None
                self._latest_view = view
                self._pusher = asyncio.create_task(self._push_loop())
                self._wake.set()
        except Exception as exc:  # noqa: BLE001
            log.warning("Casting failed: %s", exc)
            self.state, self.error = "error", str(exc)
            await loop.run_in_executor(self.executor, self._stop)
        self.notify()

    async def stop(self, notify: bool = True) -> None:
        if self._check_handle:
            self._check_handle.cancel()
            self._check_handle = None
        if self._pusher:
            self._pusher.cancel()
            self._pusher = None
        if self.cc:
            await asyncio.get_running_loop().run_in_executor(self.executor, self._stop)
        self.state, self.device, self.base_url = "idle", None, None
        if notify:
            self.notify()

    def on_view(self, view: dict) -> None:
        if self.state == "casting" and self.mode == "image":
            self._latest_view = view
            self._wake.set()

    def frame(self, key: str) -> bytes | None:
        data = self.frames.get(key)
        if data is not None:
            self._fetched[key] = time.monotonic()
        return data

    def note_tv_page(self, query: str) -> None:
        if "cast" in query:
            self._fetched["tv"] = time.monotonic()

    def _expect_fetch(self, key: str, within: float) -> None:
        """Warn if the TV never downloads what we told it to show (typically a firewall)."""
        if self._check_handle:
            self._check_handle.cancel()
        sent = time.monotonic()

        def check():
            self._check_handle = None
            if self.state != "casting" or self._fetched.get(key, 0) >= sent:
                return
            self.error = (f"The TV has not loaded anything from {self.base_url} - a firewall probably blocks "
                          f"port {self.port}. Allow it, e.g.: sudo ufw allow {self.port}/tcp")
            log.warning(self.error)
            self.notify()

        self._check_handle = asyncio.get_running_loop().call_later(within, check)

    async def _push_loop(self) -> None:
        loop = asyncio.get_running_loop()
        wait_s = float(self.config["cast"].get("wait_for_translation_s", 6))
        while self.state == "casting":
            await self._wake.wait()
            self._wake.clear()
            await asyncio.sleep(0.2)  # coalesce bursts of updates
            view = self._latest_view
            if not view or not view.get("book"):
                continue
            if view.get("translation_pending"):
                # Avoid showing a frame without translations if they are about to arrive.
                nav = view.get("nav", 0)
                if not self._pending_since or self._pending_since[0] != nav:
                    self._pending_since = (nav, time.monotonic())
                elapsed = time.monotonic() - self._pending_since[1]
                if elapsed < wait_s:
                    loop.call_later(wait_s - elapsed + 0.05, self._wake.set)
                    continue
            try:
                jpeg = await loop.run_in_executor(self.executor, self.render, view)
                digest = hashlib.sha1(jpeg).hexdigest()[:16]
                if digest == self._last_hash:
                    continue
                urls = []
                for v in self.neighbours():
                    if v is None:
                        urls.append(None)
                        continue
                    nj = await loop.run_in_executor(self.executor, self.render, v)
                    nd = hashlib.sha1(nj).hexdigest()[:16]
                    self.frames[nd] = nj
                    urls.append(f"{self.base_url}/frames/{nd}.jpg")
                self.frames[digest] = jpeg
                while len(self.frames) > 24:
                    self.frames.popitem(last=False)
                await loop.run_in_executor(self.executor, self._play_queue, urls[0],
                                           f"{self.base_url}/frames/{digest}.jpg", urls[1])
                self._last_hash = digest
                if self.error and self._fetched.get(digest):
                    self.error = None
                    self.notify()
                self._expect_fetch(digest, 10)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("Sending frame failed: %s", exc)
                self.error = f"Sending frame failed: {exc}"
                self.notify()
