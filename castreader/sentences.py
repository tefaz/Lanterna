"""Sentence splitting (pysbd) with fixes for dialogue quotes such as »Hallo!« sagte er."""

from __future__ import annotations

import functools
import re
import threading

import pysbd

PYSBD_LANGS = {
    "en", "hi", "mr", "zh", "es", "am", "ar", "hy", "bg", "ur", "ru", "pl", "fa",
    "nl", "da", "fr", "my", "el", "it", "ja", "de", "kk", "sk",
}
# Close relatives that pysbd does not know: split them with the nearest supported rules.
LANG_FALLBACK = {"nb": "da", "nn": "da", "no": "da", "sv": "da", "pt": "es", "ca": "es", "uk": "ru", "cs": "sk"}

LANG_NAMES = {
    "en": "English", "da": "Danish", "de": "German", "sv": "Swedish", "nb": "Norwegian", "no": "Norwegian",
    "nn": "Norwegian", "nl": "Dutch", "fr": "French", "es": "Spanish", "it": "Italian", "pt": "Portuguese",
    "pl": "Polish", "ru": "Russian", "fi": "Finnish", "is": "Icelandic", "la": "Latin", "el": "Greek",
    "ja": "Japanese", "zh": "Chinese", "cs": "Czech", "sk": "Slovak", "uk": "Ukrainian",
}

_QUOTES = "»«\"“”„‚‘’›‹'"
_CLOSERS = _QUOTES + ")]}"
# A run of quote/bracket characters at the start of a segment that is followed by a space,
# punctuation or the end is a *closing* quote that belongs to the previous sentence.
_LEADING_CLOSERS = re.compile(r"^([" + re.escape(_CLOSERS) + r"]+)(?=\s|$|[,.;:!?…])")
_HAS_WORD = re.compile(r"\w")

_lock = threading.Lock()


def normalize_lang(code: str | None) -> str:
    if not code:
        return ""
    code = code.strip().lower().replace("_", "-").split("-")[0]
    return {"ger": "de", "deu": "de", "eng": "en", "dan": "da", "dut": "nl", "fre": "fr", "spa": "es"}.get(code, code)


def lang_name(code: str) -> str:
    return LANG_NAMES.get(code, code)


@functools.lru_cache(maxsize=16)
def _segmenter(lang: str) -> pysbd.Segmenter:
    return pysbd.Segmenter(language=lang, clean=False)


def split_sentences(text: str, lang: str) -> list[str]:
    text = text.strip()
    if not text:
        return []
    lang = normalize_lang(lang)
    lang = lang if lang in PYSBD_LANGS else LANG_FALLBACK.get(lang, "en")
    with _lock:  # pysbd segmenters are not documented as thread-safe
        raw = [s.strip() for s in _segmenter(lang).segment(text)]
    out: list[str] = []
    for seg in _fix_segments([s for s in raw if s]):
        out.extend(_split_missed(seg))
    return out


# pysbd misses boundaries such as  »…«, sagte er. »Weiter…«  – split those, but not after abbreviations,
# initials ("J. R. R.") or ordinals ("am 3. Mai").
_MISSED = re.compile(r"([.!?…]+[«“”\"'’›)\]]*)\s+(?=[»„\"“‚‹(\[]?[A-ZÄÖÜÆØÅÉÈÀÂÎÔÛÇ])")
_WORD_BEFORE = re.compile(r"([^\s»„\"“‚‹(\[]+?)[.!?…]+[«“”\"'’›)\]]*$")
_ABBREVIATIONS = set(
    # German
    "bzw usw ca ggf evtl vgl etc inkl z.b d.h u.a o.ä nr st hr fr frl dr prof dipl ing mio mrd jh abs bd str "
    "tel geb gest sog bspw ff hl"
    # English
    " mr mrs ms mme mlle dr st jr sr vs prof gen col capt lt sgt rev hon fig no vol ch pp ed e.g i.e cf al approx"
    # Danish
    " bl.a f.eks osv mv jf pga hhv ifm vha".split()
)


def _split_missed(seg: str) -> list[str]:
    parts, start = [], 0
    for m in _MISSED.finditer(seg):
        left = seg[start:m.end(1)]
        if m.group(1).startswith("."):
            w = _WORD_BEFORE.search(left)
            word = w.group(1).lower().rstrip(".") if w else ""
            if (not word or len(word) == 1 or word in _ABBREVIATIONS or word.isdigit() or "." in word
                    or re.fullmatch(r"[ivxlcdm]+", word)):
                continue
        parts.append(left.strip())
        start = m.end()
    parts.append(seg[start:].strip())
    return [p for p in parts if p]


def _fix_segments(segments: list[str]) -> list[str]:
    out: list[str] = []
    for seg in segments:
        if out:
            m = _LEADING_CLOSERS.match(seg)
            if m:
                out[-1] += m.group(1)
                seg = seg[m.end():].lstrip()
                if not seg:
                    continue
            first = seg[0]
            if first in ",;:)]}" or first.islower() or not _HAS_WORD.search(seg):
                joiner = "" if first in ",;:)]}.!?…" else " "
                out[-1] += joiner + seg
                continue
        out.append(seg)
    return out


_STOPWORDS = {
    "en": "the and of to a in that is was he it with for as his on be at by i you had not but her she".split(),
    "de": "der die und in den von zu das mit sich des auf für ist im dem nicht ein eine als auch es an er sie".split(),
    "da": "og i at det er en til på de som med for af den ikke han var jeg har sig om der et men".split(),
    "sv": "och i att det som en på är av för med till den har de inte om ett han var jag".split(),
    "nb": "og i det som på er en til av for med at den ikke har de han var jeg seg om et".split(),
    "nl": "de en van het een in is dat op te zijn met voor niet hij die aan er ook als".split(),
    "fr": "le de la et les des en un une du est que pas pour qui dans il elle au sur".split(),
    "es": "de la que el en y a los se del las un por con no una su para es al lo".split(),
    "it": "di e il la che in un per non una del sono si le da con ha lo al".split(),
}


def guess_language(text: str) -> str:
    words = re.findall(r"[^\W\d_]+", text.lower())[:6000]
    if not words:
        return "en"
    scores = {}
    for lang, stops in _STOPWORDS.items():
        stopset = set(stops)
        scores[lang] = sum(1 for w in words if w in stopset)
    return max(scores, key=scores.get)
