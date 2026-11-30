"""Minimal semantic-version parsing and comparison (MAJOR.MINOR.PATCH[-prerelease])."""

from __future__ import annotations

import re
from functools import total_ordering

_RE = re.compile(r"^(0|[1-9]\d{0,3})\.(0|[1-9]\d{0,3})\.(0|[1-9]\d{0,3})(?:-([0-9A-Za-z.-]{1,32}))?$")


@total_ordering
class Version:
    __slots__ = ("major", "minor", "patch", "pre")

    def __init__(self, text: str) -> None:
        m = _RE.match(text.strip()) if isinstance(text, str) else None
        if not m:
            raise ValueError("invalid semantic version")
        self.major, self.minor, self.patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
        self.pre = m.group(4)

    def _key(self) -> tuple[int, int, int, int, str]:
        # A pre-release sorts before the release with the same core version.
        return (self.major, self.minor, self.patch, 0 if self.pre else 1, self.pre or "")

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Version) and self._key() == other._key()

    def __lt__(self, other: Version) -> bool:
        return self._key() < other._key()

    def __hash__(self) -> int:
        return hash(self._key())

    def __str__(self) -> str:
        return f"{self.major}.{self.minor}.{self.patch}" + (f"-{self.pre}" if self.pre else "")


def is_valid(text: str) -> bool:
    try:
        Version(text)
    except ValueError:
        return False
    return True


def lt(a: str, b: str) -> bool:
    return Version(a) < Version(b)


def loose_ge(actual: str | None, minimum: str | None) -> bool:
    """Compare platform versions such as WordPress "6.6" or PHP "8.2.12". Unknown versions are treated as unsupported."""
    if not minimum:
        return True
    if not actual:
        return False

    def parts(v: str) -> tuple[int, ...]:
        nums = re.findall(r"\d+", v.split("-")[0])[:3]
        return tuple(int(n) for n in nums) + (0,) * (3 - len(nums))

    try:
        return parts(actual) >= parts(minimum)
    except ValueError:
        return False
