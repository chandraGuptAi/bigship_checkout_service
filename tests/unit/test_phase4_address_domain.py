"""Phase 4A: shared address domain (normalisation, parsing, placeholders). Pure functions; synthetic inputs."""

from __future__ import annotations

import pytest

from app.modules.address_fill.assist import assess
from app.shared.address.normalize import place_key, state_code
from app.shared.address.parse import is_placeholder, parse


@pytest.mark.parametrize(
    ("line1", "line2", "landmark", "atype", "house", "other"),
    [
        ("Flat 12, Lotus Residency", "Linking Road", None, "apartment", "Flat 12", ("building", "Lotus Residency")),
        ("House No 45, Sector 15", "Near City Mall", None, "urban", "House No 45", ("locality", "Sector 15")),
        ("Vill Rampur, Post Khurd", "Tehsil Sadar", None, "rural", None, ("village", "Vill Rampur")),
        ("Shop 7, Crawford Market", None, None, "commercial", "Shop 7", ("commercial_unit", "Shop 7")),
        ("3rd floor, flat 12, Sunshine Heights", "off MG Road", None, "apartment", "flat 12", ("street", "off MG Road")),
        ("B-204, Block B, Saket", None, None, "urban", "B-204", ("locality", "Block B")),
        ("12 MG Road, Indiranagar", None, None, "urban", "12", ("locality", "Indiranagar")),
        ("Ward 4, Gram Panchayat Bhojpur", None, "near Hanuman mandir", "rural", None, ("landmark_phrase", "near Hanuman mandir")),
    ],
)
def test_parser_identifies_components_and_type(line1, line2, landmark, atype, house, other) -> None:  # type: ignore[no-untyped-def]
    p = parse(line1, line2, landmark)
    assert p.address_type == atype
    assert p.house_identifier == house
    assert getattr(p, other[0]) == other[1]


def test_landmark_does_not_change_address_type() -> None:
    assert parse("House No 45, Sector 15", "Near City Mall").address_type == "urban"  # 'mall' is in the landmark only


@pytest.mark.parametrize("value", ["test", "asdf", "N/A", "same as above", "xxxx", "1111", "qwerty", "...", "12345"])
def test_placeholders_detected(value: str) -> None:
    assert is_placeholder(value)


@pytest.mark.parametrize("value", ["Rampur", "Flat 12, Lotus Residency", "MG Road", "Sector 15", None, ""])
def test_real_text_is_not_a_placeholder(value: str | None) -> None:
    assert not is_placeholder(value)


def test_state_and_place_aliases() -> None:
    assert state_code("ANDAMAN & NICOBAR ISLANDS") == "AN" and state_code("orissa") == "OD" and state_code("MAHARASHTRA") == "MH"
    assert place_key("Bombay") == "mumbai" and place_key("Fixture Camp SO") == "fixture camp" and place_key("bangalore") == "bengaluru"


def test_address_fill_basic_assistance_unchanged_after_refactor() -> None:
    a = assess({"first_name": "Asha", "line1": "Flat 12, Lotus Residency", "city": "Mumbai", "state": "orissa", "pincode": "400 050"})
    assert a.normalized["state"] == "OD" and a.normalized["pincode"] == "400050"
    assert a.status == "needs_attention" and {"field": "pincode", "code": "pincode_state_mismatch"} in a.issues
