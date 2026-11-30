"""Build the WordPress connector ZIP reproducibly.

    python scripts/build_plugin_zip.py            -> dist/bigship-checkout-v<version>.zip and .sha256

* The version comes from the plugin header (single source of truth).
* Entries are sorted and carry a fixed timestamp and permissions, so the same sources give the same bytes and
  the same SHA-256.
* Only runtime files are included: tests, dotfiles, editor/OS junk and anything secret-looking are excluded, and
  the build fails if a forbidden file is present.
"""

from __future__ import annotations

import hashlib
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "connectors" / "woocommerce" / "plugin" / "bigship-checkout"
DIST = ROOT / "dist"
SLUG = "bigship-checkout"
FIXED_TIME = (2026, 1, 1, 0, 0, 0)
INCLUDE_SUFFIXES = {".php", ".css", ".js", ".txt", ".png", ".svg", ".json", ".pot"}
EXCLUDE_DIRS = {"tests", "node_modules", ".git", "vendor-dev"}
FORBIDDEN = re.compile(r"(\.env|\.pem|\.key|\.sql|\.zip|id_rsa|secret)", re.IGNORECASE)


def plugin_version() -> str:
    header = (SRC / f"{SLUG}.php").read_text(encoding="utf-8")[:8192]
    m = re.search(r"^\s*\*\s*Version:\s*(\S+)", header, re.MULTILINE)
    if not m:
        raise SystemExit("plugin header has no Version")
    return m.group(1)


def files() -> list[Path]:
    out = []
    for p in sorted(SRC.rglob("*")):
        rel = p.relative_to(SRC)
        if p.is_dir() or any(part in EXCLUDE_DIRS or part.startswith(".") for part in rel.parts):
            continue
        if FORBIDDEN.search(p.name):
            raise SystemExit(f"refusing to package forbidden-looking file: {rel}")
        if p.suffix.lower() in INCLUDE_SUFFIXES:
            out.append(p)
    return out


def build() -> tuple[Path, str]:
    version = plugin_version()
    DIST.mkdir(exist_ok=True)
    target = DIST / f"{SLUG}-v{version}.zip"
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for p in files():
            info = zipfile.ZipInfo(f"{SLUG}/{p.relative_to(SRC).as_posix()}", date_time=FIXED_TIME)
            info.external_attr = 0o644 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, p.read_bytes().replace(b"\r\n", b"\n"))
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    (DIST / f"{target.name}.sha256").write_text(f"{digest}  {target.name}\n", encoding="utf-8")
    return target, digest


if __name__ == "__main__":
    path, sha = build()
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
    print(f"built {path.relative_to(ROOT)} ({path.stat().st_size} bytes, {len(names)} files)")
    print(f"sha256 {sha}")
    sys.exit(0)
