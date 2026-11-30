"""Deterministic normalisation primitives for Indian addresses (shared; no I/O, no commercial logic).

Moved here from ``address_fill.assist`` in Phase 4 so Address Fill and Address Intelligence share one implementation.
"""

from __future__ import annotations

import re
import unicodedata

# WooCommerce 11.x state codes for India (i18n/states.php), with display names.
IN_STATES: dict[str, str] = {
    "AN": "Andaman and Nicobar Islands", "AP": "Andhra Pradesh", "AR": "Arunachal Pradesh", "AS": "Assam", "BR": "Bihar",
    "CH": "Chandigarh", "CT": "Chhattisgarh", "DD": "Daman and Diu", "DH": "Dadra and Nagar Haveli and Daman and Diu",
    "DL": "Delhi", "DN": "Dadra and Nagar Haveli", "GA": "Goa", "GJ": "Gujarat", "HP": "Himachal Pradesh", "HR": "Haryana",
    "JH": "Jharkhand", "JK": "Jammu and Kashmir", "KA": "Karnataka", "KL": "Kerala", "LA": "Ladakh", "LD": "Lakshadweep",
    "MH": "Maharashtra", "ML": "Meghalaya", "MN": "Manipur", "MP": "Madhya Pradesh", "MZ": "Mizoram", "NL": "Nagaland",
    "OD": "Odisha", "PB": "Punjab", "PY": "Puducherry", "RJ": "Rajasthan", "SK": "Sikkim", "TS": "Telangana",
    "TN": "Tamil Nadu", "TR": "Tripura", "UP": "Uttar Pradesh", "UK": "Uttarakhand", "WB": "West Bengal",
}

STATE_ALIASES: dict[str, str] = {
    "orissa": "OD", "or": "OD", "pondicherry": "PY", "pondicherry (puducherry)": "PY", "uttaranchal": "UK", "ut": "UK",
    "chattisgarh": "CT", "chhatisgarh": "CT", "cg": "CT", "new delhi": "DL", "nct of delhi": "DL", "delhi ncr": "DL",
    "j&k": "JK", "jammu & kashmir": "JK", "andaman & nicobar islands": "AN", "andaman and nicobar": "AN", "tg": "TS",
    "telengana": "TS", "dadra & nagar haveli and daman & diu": "DH", "dādra and nagar haveli and damān and diu": "DH",
    "bombay": "MH",
    # Names as printed in the India Post directory (upper-case, '&'):
    "andaman & nicobar": "AN", "dadra & nagar haveli": "DN", "daman & diu": "DD", "the dadra and nagar haveli and daman and diu": "DH",
}
_BY_NAME = {name.casefold(): code for code, name in IN_STATES.items()}

# Well-known renamed or alternate city/district spellings (public knowledge, not postal records).
DISTRICT_ALIASES: dict[str, str] = {
    "bombay": "mumbai", "calcutta": "kolkata", "madras": "chennai", "bangalore": "bengaluru", "gurgaon": "gurugram",
    "poona": "pune", "trivandrum": "thiruvananthapuram", "baroda": "vadodara", "mysore": "mysuru", "calicut": "kozhikode",
    "cochin": "kochi", "ernakulam": "kochi", "vizag": "visakhapatnam", "allahabad": "prayagraj", "benaras": "varanasi",
    "banaras": "varanasi", "pondicherry": "puducherry", "simla": "shimla", "cawnpore": "kanpur", "mangalore": "mangaluru",
    "belgaum": "belagavi", "hubli": "hubballi", "gulbarga": "kalaburagi", "bellary": "ballari", "new delhi": "delhi",
}

# First two PIN digits -> states/UTs that can legitimately use them (India Post zones; deliberately generous so the
# check produces "needs attention" only for clear contradictions). Unlisted prefixes are not checked.
PIN_PREFIX_STATES: dict[str, frozenset[str]] = {}
for _prefixes, _codes in (
    (("11",), {"DL"}), (("12", "13"), {"HR"}), (("14", "15"), {"PB"}), (("16",), {"PB", "CH", "HR"}), (("17",), {"HP"}),
    (("18",), {"JK"}), (("19",), {"JK", "LA"}), (tuple(str(n) for n in range(20, 29)), {"UP", "UK"}),
    (tuple(str(n) for n in range(30, 35)), {"RJ"}), (("36", "37", "38", "39"), {"GJ", "DD", "DH", "DN"}),
    (("40",), {"MH", "GA"}), (("41", "42", "43", "44"), {"MH"}), (("45", "46", "47", "48"), {"MP"}), (("49",), {"CT"}),
    (("50",), {"TS", "AP"}), (("51", "52"), {"AP", "TS"}), (("53",), {"AP", "TS", "PY"}), (("56", "57", "58", "59"), {"KA"}),
    (("60", "61", "62", "63", "64"), {"TN", "PY"}), (("67", "68", "69"), {"KL", "LD", "PY"}),
    (("70", "71", "72", "73", "74"), {"WB", "SK", "AN"}), (("75", "76", "77"), {"OD"}), (("78",), {"AS"}),
    (("79",), {"AR", "ML", "MN", "MZ", "NL", "TR", "AS"}), (tuple(str(n) for n in range(80, 86)), {"BR", "JH"}),
):
    for _p in _prefixes:
        PIN_PREFIX_STATES[_p] = frozenset(_codes)

_WS = re.compile(r"\s+")
PIN_RE = re.compile(r"^[1-9]\d{5}$")


def clean_text(value: str | None) -> str | None:
    if value is None:
        return None
    v = unicodedata.normalize("NFKC", value)
    v = "".join(ch for ch in v if unicodedata.category(ch)[0] != "C" or ch in "\t\n")
    v = _WS.sub(" ", v).strip(" ,")
    return v or None


def normalise_pincode(value: str | None) -> str | None:
    if value is None:
        return None
    digits = re.sub(r"[\s-]", "", unicodedata.normalize("NFKC", value))
    return digits or None


def state_code(value: str | None) -> str | None:
    """WooCommerce state code for a code, a name or a common alias; None when unknown."""
    if not value:
        return None
    v = clean_text(value) or ""
    if v.upper() in IN_STATES:
        return v.upper()
    key = v.casefold()
    return _BY_NAME.get(key) or STATE_ALIASES.get(key)


def pincode_state_consistent(pincode: str, code: str) -> bool | None:
    """True/False when the prefix is known, None when the prefix is not covered (no claim either way)."""
    allowed = PIN_PREFIX_STATES.get(pincode[:2])
    return None if allowed is None else code in allowed


def place_key(value: str | None) -> str:
    """Comparison key for city/district/post-office names: case, punctuation and common office suffixes ignored."""
    v = (clean_text(value) or "").casefold()
    v = re.sub(r"\b(s\.?o|b\.?o|h\.?o|g\.?p\.?o|post office|p\.?o)\.?$", "", v).strip()
    v = re.sub(r"[^\w]+", " ", v).strip()
    return DISTRICT_ALIASES.get(v, v)
