"""Write the OpenAPI document to docs/openapi.json (for gateway import and connector developers).

Uses throwaway settings, so no real secrets or running services are needed.
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _ephemeral_env() -> None:
    key = base64.b64encode(secrets.token_bytes(32)).decode()
    os.environ.update(
        {
            "BSC_ENVIRONMENT": "test",
            "BSC_DATABASE_URL": "postgresql+asyncpg://unused:unused@127.0.0.1:1/unused",
            "BSC_REDIS_URL": "redis://127.0.0.1:1/0",
            "BSC_TOKEN_PEPPER": secrets.token_urlsafe(48),
            "BSC_JWT_SIGNING_KEY": secrets.token_urlsafe(48),
            "BSC_LOCAL_KEKS": json.dumps({"k": key}),
            "BSC_ACTIVE_KEK_ID": "k",
            "BSC_BLIND_INDEX_KEYS": json.dumps({"1": key}),
        }
    )


def main() -> None:
    _ephemeral_env()
    from app.core.config import Settings
    from app.main import create_app

    app = create_app(Settings(_env_file=None))  # type: ignore[call-arg]
    out = ROOT / "docs" / "openapi.json"
    out.write_text(json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
