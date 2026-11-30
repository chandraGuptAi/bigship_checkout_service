"""Deterministic parsing of Indian address lines into components (shared; no I/O).

Heuristics, not a grammar: Indian addresses are free-form, mix languages and order parts freely. The parser only
reports what it can positively identify; absence of a component means "not identified", never "invalid".
Keyword lists cover common English and transliterated Hindi/regional terms used in shipping addresses.
"""

from __future__ import annotations

import re

from app.shared.address.normalize import clean_text
from app.shared.address.types import AddressComponents, AddressType

_W = r"(?<![\w])"  # word start that also works next to digits/punctuation

HOUSE_RE = re.compile(
    _W + r"(?:(?:h(?:ouse)?\.?\s*no|flat(?:\s*no)?|plot(?:\s*no)?|door(?:\s*no)?|d\.?\s*no|room(?:\s*no)?|unit|apt|apartment\s*no|"
    r"block\s*no|bldg\s*no|qtr(?:\s*no)?|quarter(?:\s*no)?|khasra(?:\s*no)?|survey\s*no|house|ghar|makan|shop|office|gala|#)"
    r"\.?\s*[:\-]?\s*[a-z]?\d+[a-z]?(?:\s*[/\-]\s*[a-z]?\d*[a-z]?)?)",
    re.I,
)
LEADING_NUMBER_RE = re.compile(r"^\s*([a-z]{0,2}\s*[-/]?\s*\d{1,5}[a-z]?(?:\s*[/\-]\s*[a-z]?\d{0,5}[a-z]?)?)\s*[,\s]", re.I)
BUILDING_RE = re.compile(
    r"([\w'. ]{2,40}?\s(?:apartments?|apts?|residency|residences|heights|towers?|complex|society|chs|co[- ]?op(?:erative)?\s+housing"
    r"|building|bldg|mansion|enclave|plaza|arcade|chambers|house|niwas|nivas|sadan|bhavan|bhawan|villas?|homes|court|gardens?|park)\b)",
    re.I,
)
STREET_RE = re.compile(
    r"([\w'. ]{1,40}?\s(?:road|rd|street|st|marg|lane|ln|gali|galli|path|highway|hwy|main|cross|avenue|ave|street no|bypass|chowk)\b"
    r"(?:\s*(?:no\.?\s*)?\d+)?)",
    re.I,
)
LOCALITY_RE = re.compile(
    r"([\w'. ]{1,40}?\s?(?:nagar|colony|sector|sec|phase|block|layout|vihar|enclave|puram|bagh|ganj|pur|wadi|peth|mohalla|mohallah"
    r"|ward|basti|kunj|extension|extn|area|town|township|camp|chawl|para|pally|palli|halli|kuppam|patti)\b(?:\s*[-\d]+[a-z]?|\s+[a-z]\b)?)",
    re.I,
)
VILLAGE_RE = re.compile(
    _W + r"(?:village|vill|vpo|v\.p\.o|gram|gaon|gaam|grama|post|po|p\.o|tehsil|tahsil|taluka|taluk|mandal|panchayat|dhani|dhana)"
    r"\.?\s*[:\-]?\s*[a-z][\w ]{1,40}",
    re.I,
)
LANDMARK_RE = re.compile(
    _W + r"(?:near|nr|opp|opposite|behind|beside|besides|next to|adjacent to|in front of|front of|ke paas|ke pass|ke samne|samne|piche"
    r"|landmark)\b\.?\s*[\w'., -]{2,60}",
    re.I,
)
COMMERCIAL_RE = re.compile(
    _W + r"(?:shop|showroom|office|shed|godown|gala|warehouse|industrial (?:area|estate)|midc|gidc|market|mall|sez|it park"
    r"|tech park|business park|pvt|ltd|llp|outlet)\b(?:\s*(?:no\.?\s*)?[a-z]?\d+[a-z]?)?",
    re.I,
)
APARTMENT_RE = re.compile(r"\b(?:flat|apartments?|apts?|towers?|residency|heights|society|chs|wing|floor)\b", re.I)

_PLACEHOLDERS = {
    "test", "testing", "asdf", "qwerty", "xyz", "abc", "na", "n/a", "null", "none", "nil", "same", "same as above", "address",
    "my address", "home", "house", "unknown", "not available", "dummy", "sample", "xxx", "aaa", "123", "-", ".", "..",
}
_REPEATED = re.compile(r"^(.)\1{3,}$")
_KEYBOARD = ("qwert", "asdfg", "zxcvb", "12345", "abcde")


def is_placeholder(value: str | None) -> bool:
    """Obviously unusable text: known fillers, a single repeated character, keyboard runs, digits only."""
    v = (clean_text(value) or "").casefold()
    if not v:
        return False
    compact = re.sub(r"[\W_]+", "", v)
    if v in _PLACEHOLDERS or compact in _PLACEHOLDERS or not compact:
        return True
    if _REPEATED.match(compact) or compact.isdigit():
        return True
    return any(compact.startswith(k) and len(compact) <= len(k) + 3 for k in _KEYBOARD)


def _first(rx: re.Pattern[str], text: str) -> str | None:
    m = rx.search(text)
    return clean_text(m.group(0)) if m else None


def classify(text: str, *, has_village: bool, has_commercial: bool) -> AddressType:
    if has_commercial:
        return "commercial"
    if APARTMENT_RE.search(text):
        return "apartment"
    if has_village:
        return "rural"
    return "urban" if text.strip() else "unknown"


def parse(line1: str | None, line2: str | None = None, landmark: str | None = None) -> AddressComponents:
    lines = [clean_text(x) for x in (line1, line2)]
    text = ", ".join(x for x in lines if x)
    house = _first(HOUSE_RE, text)
    if house is None:
        m = LEADING_NUMBER_RE.match(text + " ")
        house = clean_text(m.group(1)) if m else None
    # Landmark phrases ("near City Mall") describe surroundings, not this address: keep them out of classification.
    lm = LANDMARK_RE.search(text)
    core = (text[: lm.start()] + text[lm.end():]) if lm else text
    village = _first(VILLAGE_RE, core)
    commercial = _first(COMMERCIAL_RE, core)
    landmark_phrase = clean_text(landmark) or (clean_text(lm.group(0)) if lm else None)
    placeholders = tuple(f for f, v in (("line1", line1), ("line2", line2), ("landmark", landmark)) if is_placeholder(v))
    return AddressComponents(
        house_identifier=house,
        building=_first(BUILDING_RE, text),
        street=_first(STREET_RE, text),
        locality=_first(LOCALITY_RE, text),
        village=village,
        landmark_phrase=landmark_phrase,
        commercial_unit=commercial,
        address_type=classify(core, has_village=village is not None, has_commercial=commercial is not None),
        placeholder_fields=placeholders,
    )
