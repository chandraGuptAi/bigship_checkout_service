import pytest

from app.shared.url_safety import UnsafeUrlError, check_outbound_url, is_public_ip, normalise_site_url


def fixed(addrs: list[str]):
    async def resolver(host: str, port: int) -> list[str]:
        return addrs

    return resolver


def test_normalise_site_url() -> None:
    s = normalise_site_url("HTTPS://Shop.Example.IN:443/store")
    assert s.origin == "https://shop.example.in" and s.host == "shop.example.in" and s.port == 443
    assert normalise_site_url("https://shop.example.in:8443").origin == "https://shop.example.in:8443"
    assert normalise_site_url("https://bücher.example").host == "xn--bcher-kva.example"


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("http://shop.example.in", "scheme_not_allowed"),
        ("ftp://shop.example.in", "scheme_not_allowed"),
        ("https://user:pw@shop.example.in", "credentials_in_url"),
        ("https://shop.example.in/?a=1", "query_or_fragment_not_allowed"),
        ("https://shop.example.in:22", "port_not_allowed"),
        ("https://", "missing_host"),
        ("https://shop.example.in/\npath", "malformed_url"),
    ],
)
def test_rejected_urls(url: str, reason: str) -> None:
    with pytest.raises(UnsafeUrlError) as exc:
        normalise_site_url(url)
    assert exc.value.reason == reason


@pytest.mark.parametrize(
    "addr",
    ["127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1", "0.0.0.0",
     "::1", "fe80::1", "fc00::1", "::ffff:127.0.0.1", "224.0.0.1"],
)
def test_private_and_special_addresses_are_not_public(addr: str) -> None:
    assert not is_public_ip(addr)


async def test_outbound_blocks_private_resolution_and_literals() -> None:
    with pytest.raises(UnsafeUrlError) as exc:
        await check_outbound_url("https://rebind.example.com", resolver=fixed(["93.184.216.34", "10.0.0.5"]))
    assert exc.value.reason == "private_address"
    with pytest.raises(UnsafeUrlError):
        await check_outbound_url("https://169.254.169.254")
    with pytest.raises(UnsafeUrlError):
        await check_outbound_url("https://[::1]")
    with pytest.raises(UnsafeUrlError):
        await check_outbound_url("https://localhost")


async def test_outbound_allows_public_and_returns_pinned_addresses() -> None:
    t = await check_outbound_url("https://shop.example.in", resolver=fixed(["93.184.216.34"]))
    assert t.addresses == ("93.184.216.34",)
    assert t.site.origin == "https://shop.example.in"


async def test_outbound_dns_failure_and_local_override() -> None:
    async def failing(host: str, port: int) -> list[str]:
        raise OSError("nxdomain")

    with pytest.raises(UnsafeUrlError) as exc:
        await check_outbound_url("https://nope.example", resolver=failing)
    assert exc.value.reason == "dns_resolution_failed"
    t = await check_outbound_url("http://localhost:8080", allow_private=True, resolver=fixed(["127.0.0.1"]))
    assert t.addresses == ("127.0.0.1",)
