"""Compatibility import for the emergency reservation subsystem.

The implementation lives in :mod:`app.reservation`; this module exists so
callers can also ``from app import reserve``.
"""

from .reservation import (  # noqa: F401
    BLOCK_UNIT_BYTES,
    DEFAULT_DIRECTORY_NAME,
    DEFAULT_VOLUME,
    PENDING_PREFIX,
    READY_PREFIX,
    RESERVE_SUFFIX,
    EmergencyReservationService,
    ReadyFile,
    ReservationError,
    ReservationManager,
    ReservationService,
    get_manager,
    parse_request,
    perform,
    release,
    status,
    topup,
    warm_up_default,
)

__all__ = [
    "BLOCK_UNIT_BYTES",
    "DEFAULT_DIRECTORY_NAME",
    "DEFAULT_VOLUME",
    "PENDING_PREFIX",
    "READY_PREFIX",
    "RESERVE_SUFFIX",
    "EmergencyReservationService",
    "ReadyFile",
    "ReservationError",
    "ReservationManager",
    "ReservationService",
    "get_manager",
    "parse_request",
    "perform",
    "release",
    "status",
    "topup",
    "warm_up_default",
]
