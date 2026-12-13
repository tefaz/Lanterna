# Lanterna

An EPUB reader for the big screen. It shows **1–6 sentences at a time** with their **English and/or
Danish translation** underneath. Each "page" of the book gets an **AI-painted background**, made on
your own GPU from the book title and the full text of that page. You can **cast it to a Chromecast /
Google TV** and turn pages from your phone or computer.

![Lanterna's remote control: a German passage from Mistborn with its Danish translation over an AI-painted page picture, with reading controls on the right](presentation_screenshot.png)

```
 ┌──────────────────────── TV ─────────────────────────┐
 │  Mistborn 01 · Prolog            Page 3 / 975 · 0%  │
 │        (AI picture of the current page)             │
 │ ┌─────────────────────────────────────────────────┐ │
 │ │ Asche fiel vom Himmel. Graf Tresting runzelte…  │ │
 │ │ ENGLISH  Ash fell from the sky. Lord Tresting…  │ │
 │ │ DANSK    Aske faldt fra himlen. Grev Tresting…  │ │
 │ └─────────────────────────────────────────────────┘ │
 └─────────────────────────────────────────────────────┘
        ▲ casts / mirrors        ▲ Back / Next from your phone
```

## Quick start

```bash
./setup.sh      # one time: creates .venv, installs PyTorch for your GPU (AMD/NVIDIA/CPU) + libraries
./run.sh        # starts the server
```

Then open **http://localhost:8765** (or `http://<this-pc's-ip>:8765` on your phone). It is the
remote control. Pick a book in **Library**, press **Cast** and choose your TV.

Books are found in `books/`, in this folder, and in `~/epubs` (change this in `config.toml`). You can also drag
`.epub` files into the Library window.

**Keys** (remote or TV page): `→`/`Space` next, `←` back, `1`–`6` sentences per screen, `L` library,
`C` cast. On the TV page, a click on the right or left third turns the page and `F` toggles fullscreen.

## How it works

| Part | What it does |
|---|---|
| **Sentences** | The EPUB is split into chapters → paragraphs → sentences (pysbd, plus fixes for `»dialogue!« he said`). A screen shows up to N sentences (1–6), never across a chapter, and fewer when sentences are very long. |
| **Translations** | Shown for English and Danish (whichever isn't the book's own language). Default: **Google Translate** (free web endpoint, best quality). Offline: **OPUS-MT** (`Helsinki-NLP/opus-mt-*`, runs on the GPU) or any **Ollama** model. Cached in `data/cache.sqlite`, with the next two screens prefetched. |
| **Pages & art** | A *page* is about 260 words (one paperback page). For each page a small LLM (**Qwen2.5-1.5B-Instruct** run locally, or Ollama if available) reads the title plus the whole page and writes a picture prompt. **SDXL-Turbo** (4 steps) paints it in ~1 s on the GPU. The next page is painted ahead of time. Images are cached in `data/images/`. |
| **TV view** | `/tv`: a fixed 1920×1080 stage that scales to any screen, with cross-fading art and auto-sized text. Every screen stays in sync live through server-sent events. |
| **Chromecast** | The server itself casts (pychromecast), so any phone can be the remote. **Live page mode** (default) makes the Chromecast open the `/tv` page through the community *DashCast* receiver; the TV remote's left/right turns pages (tested on NVIDIA SHIELD). **Slides mode** (fallback) renders each screen to a 1080p JPEG for Google's built-in *Default Media Receiver*; it works on any Chromecast but the TV remote can't turn pages. |

### Other ways to get it on the TV
* **Chrome**: open `http://localhost:8765/tv`, then **⋮ → Cast… → your TV** (tab casting), or use
  the *Cast with Chrome* button in the Cast dialog.
* **Smart-TV / tablet browser**: open `http://<pc-ip>:8765/tv` directly. The arrow keys on the TV remote turn pages.

## Configuration

Copy `config.example.toml` to `config.toml`. All options are listed and explained there. Useful ones:

* `translation.provider`: `google` | `marian` (offline) | `ollama` | `off`. You can also change this in the UI.
* `images.model`: any diffusers text-to-image model, e.g. `stabilityai/sd-turbo` (smaller and faster).
* `images.provider = "a1111"`: use an AUTOMATIC1111/Forge WebUI (`--api`) instead of the built-in generator.
* `images.prompt_writer`: `auto` | `ollama` | `local` | `heuristic`.
* `cast.known_hosts`: Chromecast IPs, if they aren't discovered automatically.

To use Ollama, start it (`sudo systemctl start ollama`) and pull a model, e.g. `ollama pull gemma3:12b`.
Set `translation.provider = "ollama"` and/or let the prompt writer pick it up automatically.

## Troubleshooting

* **TV not found**: the PC and the Chromecast must be on the same network. mDNS can be blocked by a
  firewall. Allow UDP 5353, or put the TV's IP in `cast.known_hosts`.
* **TV shows a black screen / "can't load"**: the Chromecast fetches images from this PC, so the
  port (8765) must be reachable from the LAN. Open it in your firewall, e.g. `sudo ufw allow 8765/tcp`.
  If the PC has several network interfaces, set `server.public_url`.
* **First picture is slow**: the first run downloads the models (SDXL-Turbo ≈ 7 GB, Qwen ≈ 3 GB,
  OPUS-MT ≈ 300 MB each) into `~/.cache/huggingface`.
* **"Google Translate is rate-limiting this PC"**: Google's free endpoint blocks very fast use for a
  while (e.g. when you flick through many screens). The offline OPUS-MT model takes over automatically
  until it lifts. If you'd rather always stay offline, pick *OPUS-MT* in the Translation menu.
* **Check the slide the TV gets**: open `http://localhost:8765/api/frame/preview.jpg`.

## Project layout

```
castreader/
  epub.py        EPUB → chapters, paragraphs, sentences
  sentences.py   sentence splitting, language detection
  library.py     book scanning, pages/screens, reading progress
  translate.py   Google / OPUS-MT / Ollama translation + cache
  prompts.py     page text → picture prompt (LLM or heuristic)
  imagegen.py    SDXL-Turbo / A1111 page art, priority queue
  reader.py      the shared reading session (navigation, prefetching, broadcasting)
  render.py      1080p slide rendering for casting
  cast.py        Chromecast discovery + casting (slides / live page)
  server.py      FastAPI routes, server-sent events
web/
  index.html, app.js, app.css   remote control
  tv.html, tv.js, tv.css        TV display
  fonts/Literata*.ttf           reading font (SIL Open Font License)
```
