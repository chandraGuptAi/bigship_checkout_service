"""Register a built connector ZIP in the LOCAL release registry (artifact store + plugin_releases, signed).

    python scripts/publish_release.py dist/bigship-checkout-v0.1.0.zip [--channel dev]

Releases are published with ``production_ready = false``. Marking a build production-ready is a human release
decision and is not automated. The local Ed25519 signing key comes from .env
(BSC_PLUGIN_SIGNING_PRIVATE_KEY). Production signing keys belong in an HSM/KMS (REQUIREMENTS Q10).
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


async def main() -> None:
    from app.core.config import Settings
    from app.core.dependencies import Container
    from app.core.exceptions import NotFound
    from app.modules.plugin_management.service import ReleaseService, ReleaseSpec
    from app.modules.plugin_management.signing import load_private_key, public_key_b64

    ap = argparse.ArgumentParser()
    ap.add_argument("zip", type=Path)
    ap.add_argument("--channel", default="dev", choices=["dev", "beta", "stable"])
    ap.add_argument("--min-supported", default="0.1.0")
    ap.add_argument("--notes", default="Development pre-release. Not production-ready.")
    args = ap.parse_args()

    data = args.zip.read_bytes()
    with zipfile.ZipFile(args.zip) as z:
        header = z.read("bigship-checkout/bigship-checkout.php")[:8192].decode()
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
                print(f"release {version} already registered (sha256 {existing.sha256}); releases are immutable")
                return
            except NotFound:
                pass
            r = await svc.publish(
                ReleaseSpec(version=version, min_wp=field("Requires at least"), min_php=field("Requires PHP"),
                            min_wc=field("WC requires at least"), tested_wp="6.7", tested_wc=field("WC tested up to"),
                            min_supported_connector_version=args.min_supported, channel=args.channel,
                            release_notes=args.notes[:2000]),
                data, signing_key_pem=pem, signing_key_id=settings.plugin_signing_key_id,
            )
        print(f"registered {r.plugin_slug} {r.version} channel={r.channel} production_ready={r.production_ready}")
        print(f"sha256    {r.sha256}")
        print(f"signature {r.signature} (key {r.signing_key_id}, public {public_key_b64(load_private_key(pem))})")
    finally:
        await container.close()


if __name__ == "__main__":
    asyncio.run(main())
