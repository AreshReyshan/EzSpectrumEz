"""Spectrum data collection."""

from .client import AuthExpired, AuthState, NotConfigured, SpectrumClient, SpectrumError, TransientError

__all__ = [
    "AuthExpired",
    "AuthState",
    "NotConfigured",
    "SpectrumClient",
    "SpectrumError",
    "TransientError",
]
