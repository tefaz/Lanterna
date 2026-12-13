"""Configuration: built-in defaults, overridden by config.toml, overridden by settings changed in the UI."""

from __future__ import annotations

import copy
import json
import os
import socket
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT / "web"

DEFAULTS: dict[str, Any] = {
    "server": {
        "host": "0.0.0.0",
        "port": 8765,
        # URL the Chromecast uses to reach this machine. Empty = auto-detect the LAN address.
        "public_url": "",
        "data_dir": "data",
    },
    "library": {
        # Folders scanned for .epub files (relative paths are relative to the project folder).
        "dirs": ["books", ".", "~/epubs"],
    },
    "reader": {
        "sentences_per_view": 3,  # 1-6
        "max_words_per_view": 120,  # very long sentences reduce how many fit on one screen
        "words_per_page": 260,  # a "page" (one background image) is ~ a paperback page
        "show_original": True,
        "show_en": True,
        "show_da": True,
        "layout": "stacked",  # stacked | interleaved
        "font_scale": 1.0,
        "hide_text": False,  # show only the picture
    },
    "translation": {
        "provider": "google",  # google | marian | ollama | off
        "fallback": "marian",  # used when the main provider fails ("" = none)
        "ollama_url": "http://127.0.0.1:11434",
        "ollama_model": "gemma3:12b",
        "device": "auto",  # for marian: auto | cuda | cpu
    },
    "images": {
        "enabled": True,
        "provider": "diffusers",  # diffusers | a1111 | off
        "model": "auto",  # auto = sdxl-turbo on GPU, sd-turbo on CPU; or any diffusers text2image repo id
        "steps": 4,
        "guidance": 0.0,
        "width": 1024,
        "height": 576,
        "device": "auto",
        "style": "atmospheric fantasy book illustration, cinematic lighting, painterly, rich detail",
        "negative": "text, letters, words, watermark, signature, logo, frame, border, blurry, deformed",
        "a1111_url": "http://127.0.0.1:7860",
        # How the page text is condensed into an image prompt: auto | ollama | local | heuristic
        "prompt_writer": "auto",
        "prompt_llm": "Qwen/Qwen2.5-1.5B-Instruct",
        "ollama_prompt_model": "",  # empty = use translation.ollama_model
        "prefetch_pages": 1,
        "unload_after_min": 10,  # free the GPU memory after this many idle minutes (0 = never)
    },
    "cast": {
        "mode": "live",  # live (web page on the TV; TV-remote arrows turn pages) | image (plain slides, fallback)
        "known_hosts": [],  # Chromecast IPs, if mDNS discovery does not find them
        "frame_width": 1920,
        "frame_height": 1080,
        "wait_for_translation_s": 6.0,
    },
}

# Settings the UI is allowed to change at runtime (section, key).
RUNTIME_KEYS = {
    ("reader", "sentences_per_view"),
    ("reader", "show_original"),
    ("reader", "show_en"),
    ("reader", "show_da"),
    ("reader", "layout"),
    ("reader", "font_scale"),
    ("reader", "hide_text"),
    ("translation", "provider"),
    ("images", "enabled"),
    ("cast", "mode"),
}


def _deep_merge(base: dict, extra: dict) -> dict:
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value
    return base


class Config:
    """Dict-backed config with persistence of UI-changed settings in data/settings.json."""

    def __init__(self, path: str | os.PathLike | None = None):
        self.path = Path(path or os.environ.get("CASTREADER_CONFIG", ROOT / "config.toml"))
        self.data: dict[str, Any] = copy.deepcopy(DEFAULTS)
        if self.path.exists():
            with open(self.path, "rb") as fh:
                _deep_merge(self.data, tomllib.load(fh))
        self.data_dir = self.resolve_path(self.data["server"]["data_dir"])
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._settings_file = self.data_dir / "settings.json"
        if self._settings_file.exists():
            try:
                saved = json.loads(self._settings_file.read_text("utf-8"))
                for section, values in saved.items():
                    for key, value in values.items():
                        if (section, key) in RUNTIME_KEYS:
                            self.data[section][key] = value
            except (OSError, ValueError):
                pass

    def __getitem__(self, section: str) -> dict[str, Any]:
        return self.data[section]

    @staticmethod
    def resolve_path(p: str) -> Path:
        path = Path(os.path.expanduser(p))
        return path if path.is_absolute() else (ROOT / path).resolve()

    def set_runtime(self, section: str, key: str, value: Any) -> None:
        if (section, key) not in RUNTIME_KEYS:
            raise KeyError(f"{section}.{key} cannot be changed at runtime")
        self.data[section][key] = value
        # Remember only what was changed in the UI, so other config.toml edits still take effect.
        try:
            saved = json.loads(self._settings_file.read_text("utf-8"))
        except (OSError, ValueError):
            saved = {}
        saved.setdefault(section, {})[key] = value
        tmp = self._settings_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(saved, indent=2), "utf-8")
        tmp.replace(self._settings_file)


def lan_ip() -> str:
    """This machine's address on the local network (what phones and Chromecasts should use)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))  # no packet is sent
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()
