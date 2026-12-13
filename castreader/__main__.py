"""Run with:  python -m castreader  [--port 8765] [--config config.toml]"""

from __future__ import annotations

import argparse
import logging
import os

import uvicorn

from .config import Config, lan_ip
from .server import create_app


def main() -> None:
    parser = argparse.ArgumentParser(description="Lanterna – EPUB reader with translations, AI art and Chromecast")
    parser.add_argument("--config", help="path to config.toml")
    parser.add_argument("--host", help="interface to listen on (default 0.0.0.0 = whole LAN)")
    parser.add_argument("--port", type=int, help="port (default 8765)")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%H:%M:%S")
    for noisy in ("httpx", "httpx2", "httpcore", "huggingface_hub", "pychromecast", "zeroconf", "urllib3", "diffusers", "transformers"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

    config = Config(args.config)
    host = args.host or config["server"]["host"]
    port = args.port or int(config["server"]["port"])
    ip = lan_ip()
    print(f"\n  Lanterna is starting…\n"
          f"    Remote control:  http://localhost:{port}/    (or http://{ip}:{port}/ from your phone)\n"
          f"    TV display:      http://{ip}:{port}/tv\n", flush=True)
    uvicorn.run(create_app(config, port), host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
