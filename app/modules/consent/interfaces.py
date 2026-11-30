"""Public interface of ``consent``. ``address_fill`` uses :class:`ConsentService` through this module only."""

from __future__ import annotations

from app.modules.consent.service import ConsentService

__all__ = ["ConsentService"]
