"""Render the current view as a 1920x1080 JPEG for casting to the Chromecast Default Media Receiver."""

from __future__ import annotations

import io
import subprocess
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from .config import WEB_DIR

ORIGINAL = (247, 241, 227)
EN_TEXT = (244, 222, 176)
EN_ACCENT = (242, 196, 109)
DA_TEXT = (206, 227, 250)
DA_ACCENT = (142, 197, 255)
MUTED = (200, 196, 186)
LANG_STYLE = {
    "en": ("ENGLISH", EN_ACCENT, EN_TEXT),
    "da": ("DANSK", DA_ACCENT, DA_TEXT),
}


def _system_font() -> str | None:
    try:
        out = subprocess.run(["fc-match", "-f", "%{file}", "serif"], capture_output=True, text=True, timeout=5)
        return out.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


@lru_cache(maxsize=1)
def _font_path() -> str | None:
    p = WEB_DIR / "fonts" / "Literata.ttf"
    return str(p) if p.exists() else _system_font()


@lru_cache(maxsize=256)
def font(size: int, weight: int = 400) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    path = _font_path()
    if not path:
        return ImageFont.load_default(size)
    f = ImageFont.truetype(path, size)
    try:
        axes = f.get_variation_axes()
        values = []
        for axis in axes:
            name = axis["name"].decode() if isinstance(axis["name"], bytes) else str(axis["name"])
            if "ptical" in name:
                values.append(max(axis["minimum"], min(axis["maximum"], int(size * 0.5))))
            elif "eight" in name:
                values.append(max(axis["minimum"], min(axis["maximum"], weight)))
            else:
                values.append(axis["default"])
        f.set_variation_by_axes(values)
    except (OSError, AttributeError, KeyError):
        pass  # not a variable font
    return f


def _wrap(text: str, f, width: float) -> list[str]:
    lines, cur = [], ""
    for word in text.split():
        trial = f"{cur} {word}" if cur else word
        if f.getlength(trial) <= width:
            cur = trial
            continue
        if cur:
            lines.append(cur)
        while f.getlength(word) > width and len(word) > 1:  # break overlong tokens
            cut = len(word)
            while cut > 1 and f.getlength(word[:cut]) > width:
                cut -= 1
            lines.append(word[:cut])
            word = word[cut:]
        cur = word
    if cur:
        lines.append(cur)
    return lines


def _blocks(view: dict) -> list[dict]:
    """Logical text blocks: {kind: text|label|gap, text, size_factor, color, weight}."""
    s = view["settings"]
    sentences = view["sentences"]
    langs = [l for l in view["langs"] if s.get(f"show_{l}")]
    show_orig = s.get("show_original", True) or not langs
    blocks: list[dict] = []

    def tr(sent: dict, lang: str) -> tuple[str, bool]:
        t = (sent.get("tr") or {}).get(lang)
        return (t, True) if t else ("…", False)

    if s.get("layout") == "interleaved":
        for n, sent in enumerate(sentences):
            if n:
                blocks.append({"kind": "gap", "f": 0.55})
            if show_orig:
                blocks.append({"kind": "text", "text": sent["text"], "f": 1.0, "color": ORIGINAL})
            for lang in langs:
                _, _, color = LANG_STYLE.get(lang, ("", MUTED, MUTED))
                text, ok = tr(sent, lang)
                blocks.append({"kind": "text", "text": text, "f": 0.74, "color": color if ok else MUTED,
                               "bar": LANG_STYLE.get(lang, ("", MUTED))[1]})
        return blocks

    def paragraphs(get) -> list[str]:
        paras, cur = [], []
        for sent in sentences:
            if sent.get("para_start") and cur:
                paras.append(" ".join(cur))
                cur = []
            cur.append(get(sent))
        if cur:
            paras.append(" ".join(cur))
        return paras

    if show_orig:
        for n, p in enumerate(paragraphs(lambda x: x["text"])):
            if n:
                blocks.append({"kind": "gap", "f": 0.35})
            blocks.append({"kind": "text", "text": p, "f": 1.0, "color": ORIGINAL})
    for lang in langs:
        label, accent, color = LANG_STYLE.get(lang, (lang.upper(), MUTED, MUTED))
        if blocks:
            blocks.append({"kind": "gap", "f": 0.7})
        blocks.append({"kind": "label", "text": label, "f": 0.34, "color": accent})
        texts = paragraphs(lambda x, lang=lang: tr(x, lang)[0])
        ok = all(tr(x, lang)[1] for x in sentences)
        for n, p in enumerate(texts):
            if n:
                blocks.append({"kind": "gap", "f": 0.3})
            blocks.append({"kind": "text", "text": p, "f": 0.8, "color": color if ok else MUTED})
    return blocks


def _layout(blocks: list[dict], size: int, width: int) -> tuple[list[tuple], int]:
    """Return draw ops [(kind, x, y, text, font, color, extra)] and the total height."""
    ops, y = [], 0
    for b in blocks:
        if b["kind"] == "gap":
            y += int(size * b["f"])
            continue
        fsize = max(12, int(size * b["f"]))
        if b["kind"] == "label":
            f = font(fsize, 650)
            ops.append(("label", 0, y, b["text"], f, b["color"], None))
            y += int(fsize * 1.9)
            continue
        f = font(fsize, 400)
        indent = int(size * 0.5) if b.get("bar") else 0
        lines = _wrap(b["text"], f, width - indent)
        lh = int(fsize * 1.36)
        top = y
        for line in lines:
            ops.append(("text", indent, y, line, f, b["color"], None))
            y += lh
        if b.get("bar"):
            ops.append(("bar", 0, top + int(fsize * 0.2), "", None, b["bar"], y - top - int(fsize * 0.3)))
    return ops, y


def _cover_fit(img: Image.Image, w: int, h: int) -> Image.Image:
    scale = max(w / img.width, h / img.height)
    nw, nh = max(w, int(img.width * scale + 0.5)), max(h, int(img.height * scale + 0.5))
    img = img.resize((nw, nh), Image.LANCZOS)
    left, top = (nw - w) // 2, (nh - h) // 2
    return img.crop((left, top, left + w, top + h))


def _background(bg_path: Path | None, cover: bytes | None, w: int, h: int) -> Image.Image:
    if bg_path and bg_path.exists():
        return _cover_fit(Image.open(bg_path).convert("RGB"), w, h)
    if cover:
        try:
            img = _cover_fit(Image.open(io.BytesIO(cover)).convert("RGB"), w, h)
            img = img.filter(ImageFilter.GaussianBlur(40))
            return Image.blend(img, Image.new("RGB", (w, h), (8, 8, 14)), 0.45)
        except OSError:
            pass
    grad = Image.linear_gradient("L").resize((w, h)).convert("RGB")
    return Image.blend(Image.new("RGB", (w, h), (26, 24, 38)), grad, 0.12)


def render_frame(view: dict, bg_path: Path | None, cover: bytes | None, width: int = 1920,
                 height: int = 1080) -> bytes:
    k = height / 1080
    img = _background(bg_path, cover, width, height)

    # Darken towards the bottom so the panel and header stay readable.
    shade = Image.linear_gradient("L").resize((width, height))
    shade = shade.point(lambda v: int(40 + v * 0.55))
    img = Image.composite(Image.new("RGB", (width, height), (0, 0, 0)), img, shade)

    if view["settings"].get("hide_text"):
        out = io.BytesIO()
        img = _background(bg_path, cover, width, height)  # the picture alone, undimmed
        img.save(out, "JPEG", quality=90, optimize=True)
        return out.getvalue()

    margin_x, margin_bottom, header_h = int(150 * k), int(64 * k), int(110 * k)
    pad_x, pad_y = int(64 * k), int(48 * k)
    panel_w = width - 2 * margin_x
    text_w = panel_w - 2 * pad_x
    max_text_h = height - margin_bottom - header_h - 2 * pad_y

    blocks = _blocks(view)
    scale = float(view["settings"].get("font_scale", 1.0) or 1.0)

    def search(lo: int, hi: int, limit: int):
        best = None
        while lo <= hi:  # binary search the biggest font that fits
            mid = (lo + hi) // 2
            ops, total = _layout(blocks, mid, text_w)
            if total <= limit:
                best = (mid, ops, total)
                lo = mid + 1
            else:
                hi = mid - 1
        return best

    # Prefer a panel that leaves the top ~40% of the picture visible, as long as text stays big;
    # otherwise use the full height with smaller text.
    comfy = int(38 * k * scale)
    preferred_h = int(height * 0.6) - 2 * pad_y
    best = search(comfy, int(54 * k * scale), preferred_h) or search(int(18 * k), comfy, max_text_h)
    if best is None:
        size = int(18 * k)
        ops, total = _layout(blocks, size, text_w)
    else:
        size, ops, total = best

    panel_h = min(total + 2 * pad_y, height - margin_bottom - header_h)
    px0, py0 = margin_x, height - margin_bottom - panel_h
    box = (px0, py0, px0 + panel_w, py0 + panel_h)

    # Frosted glass panel.
    region = img.crop(box).filter(ImageFilter.GaussianBlur(int(22 * k)))
    region = Image.blend(region, Image.new("RGB", region.size, (10, 10, 16)), 0.58)
    mask = Image.new("L", region.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, region.width - 1, region.height - 1), radius=int(28 * k), fill=255)
    img.paste(region, box[:2], mask)
    draw = ImageDraw.Draw(img, "RGBA")
    draw.rounded_rectangle(box, radius=int(28 * k), outline=(255, 255, 255, 34), width=max(1, int(2 * k)))

    tx, ty = px0 + pad_x, py0 + pad_y
    for kind, x, y, text, f, color, extra in ops:
        if kind == "bar":
            draw.rounded_rectangle((tx + x, ty + y, tx + x + max(3, int(4 * k)), ty + y + max(4, extra)),
                                   radius=2, fill=color + (200,))
        elif kind == "label":
            spaced = " ".join(text)  # letter-spacing
            draw.text((tx + x, ty + y), spaced, font=f, fill=color)
        else:
            draw.text((tx + x, ty + y), text, font=f, fill=color)

    # Header: book · chapter  |  page · percent
    hf = font(int(26 * k), 500)
    book = view.get("book") or {}
    chapter = (view.get("chapter") or {}).get("title", "")
    left = " · ".join(x for x in (book.get("title", ""), chapter) if x)
    page = view.get("page") or {}
    right = f"Page {page.get('index', 0) + 1} / {page.get('count', 1)}  ·  {round(view.get('progress', 0) * 100)}%"
    hy = int(48 * k)
    for dx, dy, col in ((0, 2, (0, 0, 0, 150)), (0, 0, (240, 236, 226, 235))):
        draw.text((margin_x + dx, hy + dy), left, font=hf, fill=col)
        draw.text((width - margin_x - hf.getlength(right) + dx, hy + dy), right, font=hf, fill=col)

    # Progress line.
    bar_y = height - int(18 * k)
    draw.rounded_rectangle((margin_x, bar_y, width - margin_x, bar_y + int(4 * k)), radius=2, fill=(255, 255, 255, 40))
    filled = margin_x + int((width - 2 * margin_x) * max(0.0, min(1.0, view.get("progress", 0))))
    draw.rounded_rectangle((margin_x, bar_y, max(margin_x + 4, filled), bar_y + int(4 * k)), radius=2,
                           fill=EN_ACCENT + (220,))

    out = io.BytesIO()
    img.save(out, "JPEG", quality=88, optimize=True)
    return out.getvalue()
