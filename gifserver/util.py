"""Small helpers shared by every module: ids, query normalising, sizes, logging."""

import hashlib
import json
import re
import secrets
import sys
import time
import unicodedata

ID_PATTERN = re.compile(r"^g_[A-Za-z0-9_-]{4,64}$")
SEARCH_ID_PATTERN = re.compile(r"^s_[A-Za-z0-9_-]{4,64}$")

_SIZE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kmgt]?)i?b?\s*$", re.IGNORECASE)
_UNITS = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3, "t": 1024**4}


def parse_size(text) -> int:
    """'2GB', '500 MB', '1.5g' or a plain byte count."""
    if isinstance(text, int):
        return text
    match = _SIZE.match(str(text))
    if not match:
        raise ValueError(f"not a size: {text!r}")
    return int(float(match.group(1)) * _UNITS[match.group(2).lower()])


def gif_id(provider: str, source_id: str) -> str:
    """The server's own id for a GIF: stable for the same source item, so finding it twice keeps its id."""
    return "g_" + hashlib.sha256(f"{provider}:{source_id}".encode()).hexdigest()[:16]


def new_search_id() -> str:
    return "s_" + secrets.token_hex(4)


def valid_id(value) -> bool:
    return isinstance(value, str) and bool(ID_PATTERN.match(value))


def normalize_query(query: str) -> str:
    """Lower case, one space between words, no surrounding punctuation: 'Facepalm!! ' and 'facepalm' are one query."""
    text = unicodedata.normalize("NFKC", query).lower()
    text = re.sub(r"\s+", " ", text).strip()
    return text.strip(" .,!?;:'\"“”‘’").strip()


STOPWORDS = set("""a an the me my i im i'm when you your u ur it its it's is are was be being been am to of in on at for
with that this so just like when's whenever how what about as by from or and but very really""".split())

LEAD_INS = ("me when ", "me after ", "me trying to ", "when you ", "when your ", "when the ", "when ", "me ", "mfw ",
            "tfw ", "that feeling when ")


def keyword_phrase(norm: str) -> str:
    """'me when the build finally passes' -> 'build finally passes': what a GIF site's keyword search wants."""
    text = norm
    for lead in LEAD_INS:
        if text.startswith(lead):
            text = text[len(lead):]
            break
    words = [w for w in re.findall(r"[\w']+", text) if w not in STOPWORDS]
    return " ".join(words[:5])


def heuristic_plan(norm: str) -> list:
    """The searches to run without a model: the query itself and its keywords."""
    phrases = [norm[:80]]
    keywords = keyword_phrase(norm)
    if keywords and keywords != phrases[0]:
        phrases.append(keywords)
    return phrases


def stable_key(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:32]


_log_lock = None


def log(message: str):
    print(f"[{time.strftime('%H:%M:%S')}] {message}", file=sys.stdout, flush=True)


def first_line(*outputs) -> str:
    for output in outputs:
        if isinstance(output, bytes):
            output = output.decode("utf-8", "replace")
        for line in (output or "").splitlines():
            if line.strip():
                return line.strip()[:200]
    return "no output"
