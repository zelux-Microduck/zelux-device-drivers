"""Compatibility imports for the shared fan service driver."""
from ..fan import (
    DEFAULT_CURVE, DEFAULT_PCT, FANS, SOCKET_API_VERSION, FanHelper, FanOutcomeUnknown,
    FanRequestError, FanServiceDriver as RadxaFan, FanUnavailable, clamp_pct, curve_pct,
    normalize_curve,
)

__all__ = ["DEFAULT_CURVE", "DEFAULT_PCT", "FANS", "SOCKET_API_VERSION", "FanHelper",
           "FanOutcomeUnknown", "FanRequestError", "RadxaFan", "FanUnavailable",
           "clamp_pct", "curve_pct", "normalize_curve"]
