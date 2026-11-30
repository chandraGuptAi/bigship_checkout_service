"""Installation lifecycle state machine (WOOCOMMERCE_INTEGRATION §2).

Installation status, store connection status, subscription status and module activation are tracked separately.
This machine covers only the installation.
"""

from __future__ import annotations

from enum import StrEnum

from app.core.exceptions import InvalidStateTransition

INSTALLATION_STATES = (
    "REGISTERED",
    "PENDING_AUTHORIZATION",
    "AUTHORIZED",
    "CONFIGURING",
    "TESTING",
    "ACTIVE",
    "INACTIVE",
    "SUSPENDED",
    "DISCONNECTED",
)


class Event(StrEnum):
    INITIATE_CONNECT = "initiate_connect"
    CONNECT_DENIED = "connect_denied"
    CODE_EXCHANGED = "code_exchanged"
    CONFIG_FETCHED = "config_fetched"
    CHECKS_FAILED = "checks_failed"
    CHECKS_PASSED = "checks_passed"
    DEACTIVATED = "deactivated"
    REACTIVATED = "reactivated"
    SUSPENDED = "suspended"
    REINSTATED = "reinstated"
    DISCONNECTED = "disconnected"


_CONNECTED = ("AUTHORIZED", "CONFIGURING", "TESTING", "ACTIVE")

TRANSITIONS: dict[Event, dict[str, str]] = {
    Event.INITIATE_CONNECT: {
        "REGISTERED": "PENDING_AUTHORIZATION",
        "PENDING_AUTHORIZATION": "PENDING_AUTHORIZATION",  # a fresh attempt replaces an abandoned one
        "DISCONNECTED": "PENDING_AUTHORIZATION",
    },
    Event.CONNECT_DENIED: {"PENDING_AUTHORIZATION": "REGISTERED"},
    Event.CODE_EXCHANGED: {"PENDING_AUTHORIZATION": "AUTHORIZED"},
    Event.CONFIG_FETCHED: {"AUTHORIZED": "CONFIGURING", "CONFIGURING": "CONFIGURING", "TESTING": "TESTING", "ACTIVE": "ACTIVE"},
    Event.CHECKS_FAILED: {"AUTHORIZED": "TESTING", "CONFIGURING": "TESTING", "TESTING": "TESTING", "ACTIVE": "TESTING"},
    Event.CHECKS_PASSED: {"CONFIGURING": "ACTIVE", "TESTING": "ACTIVE", "ACTIVE": "ACTIVE"},
    Event.DEACTIVATED: {s: "INACTIVE" for s in _CONNECTED},
    Event.SUSPENDED: {s: "SUSPENDED" for s in (*_CONNECTED, "INACTIVE")},
    Event.DISCONNECTED: {s: "DISCONNECTED" for s in INSTALLATION_STATES},
}


def next_state(current: str, event: Event, *, previous: str | None = None) -> str:
    """Return the new state or raise :class:`InvalidStateTransition`.

    REACTIVATED restores the state recorded before deactivation, and REINSTATED (operator action) returns a
    suspended installation to AUTHORIZED. The connector must then re-run its checks.
    """
    if event is Event.REACTIVATED:
        if current == "INACTIVE" and previous in _CONNECTED:
            return previous
        raise InvalidStateTransition()
    if event is Event.REINSTATED:
        if current == "SUSPENDED":
            return "AUTHORIZED"
        raise InvalidStateTransition()
    target = TRANSITIONS[event].get(current)
    if target is None:
        raise InvalidStateTransition()
    return target


def is_connected(state: str) -> bool:
    return state in _CONNECTED
