"""Base exception for CareerBench."""
from __future__ import annotations


class CareerBenchError(Exception):
    """Base class for errors raised by CareerBench code."""


class MissingProviderKey(ValueError):
    """A provider's API key is set neither on the Settings page nor in ``.env``."""

    def __init__(self, setting_name: str) -> None:
        super().__init__(f"{setting_name} is not set in this deployment")
        self.setting_name = setting_name
