"""Register a built connector ZIP in the LOCAL release registry (artifact store + plugin_releases, signed).

    python scripts/publish_release.py dist/zipsip-v0.5.0.zip [--channel dev]

Releases are published with ``production_ready = false``. Marking a build production-ready is a human release
decision and is not automated. The local Ed25519 signing key comes from .env
(BSC_PLUGIN_SIGNING_PRIVATE_KEY). Production signing keys belong in an HSM/KMS (REQUIREMENTS Q10).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


DEFAULT_NOTES = "Development pre-release. Not production-ready."


async def publish(zip_path: Path, *, channel: str = "dev", min_supported: str = "0.1.0", notes: str = DEFAULT_NOTES) -> None:
    """Register ``zip_path`` as the release for its header version. Also used by build_plugin_zip.py --publish."""
    from app.core.config import Settings
    from app.core.dependencies import Container
    from app.core.exceptions import NotFound
    from app.modules.plugin_management.service import ReleaseService, ReleaseSpec
    from app.modules.plugin_management.signing import load_private_key, public_key_b64

    data = zip_path.read_bytes()
    with zipfile.ZipFile(zip_path) as z:
        header = z.read("zipsip/zipsip.php")[:8192].decode()
    field = lambda name: re.search(rf"^\s*\*\s*{name}:\s*(\S+)", header, re.MULTILINE).group(1)  # noqa: E731
    version = field("Version")

    settings = Settings()  # type: ignore[call-arg]
    if not settings.plugin_signing_private_key:
        raise SystemExit("BSC_PLUGIN_SIGNING_PRIVATE_KEY is not set (run scripts/generate_dev_env.py)")
    pem = settings.plugin_signing_private_key.get_secret_value()
    container = Container.build(settings)
    try:
        async with container.session_factory() as s, s.begin():
            svc = ReleaseService(s, container.artifact_store)
            try:
                existing = await svc.by_version(version)
                if existing.sha256 != hashlib.sha256(data).hexdigest():
                    raise SystemExit(f"release {version} is already registered with different bytes (sha256 {existing.sha256}). "
                                     "Releases are immutable: bump 'Version:' in zipsip.php and build again.")
                print(f"release {version} already registered with these bytes (sha256 {existing.sha256})")
                return
            except NotFound:
                pass
            r = await svc.publish(
                ReleaseSpec(version=version, min_wp=field("Requires at least"), min_php=field("Requires PHP"),
                            min_wc=field("WC requires at least"), tested_wp="6.7", tested_wc=field("WC tested up to"),
                            min_supported_connector_version=min_supported, channel=channel,
                            release_notes=notes[:2000]),
                data, signing_key_pem=pem, signing_key_id=settings.plugin_signing_key_id,
            )
        print(f"registered {r.plugin_slug} {r.version} channel={r.channel} production_ready={r.production_ready}")
        print(f"sha256    {r.sha256}")
        print(f"signature {r.signature} (key {r.signing_key_id}, public {public_key_b64(load_private_key(pem))})")
    finally:
        await container.close()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("zip", type=Path)
    ap.add_argument("--channel", default="dev", choices=["dev", "beta", "stable"])
    ap.add_argument("--min-supported", default="0.1.0")
    ap.add_argument("--notes", default=DEFAULT_NOTES)
    a = ap.parse_args()
    asyncio.run(publish(a.zip, channel=a.channel, min_supported=a.min_supported, notes=a.notes))


if __name__ == "__main__":
    main()
