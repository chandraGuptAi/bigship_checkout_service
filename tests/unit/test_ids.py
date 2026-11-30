from app.shared.ids import uuid7


def test_uuid7_version_variant_and_ordering() -> None:
    ids = [uuid7() for _ in range(500)]
    assert all(u.version == 7 for u in ids)
    assert all(u.variant == "specified in RFC 4122" for u in ids)
    assert len(set(ids)) == 500
    # Millisecond-resolution timestamp prefix is non-decreasing.
    prefixes = [u.int >> 80 for u in ids]
    assert prefixes == sorted(prefixes)
