"""TEMPORAL.

Period and resolution names shared across the domains: the patterns that validate them
and the conversion of a raw data directory's resolution into a time step.
"""

import re

import pandas as pd

from rbc.utils.errors import InvalidError

# Patterns for enforcing & matching task-specific formats (e.g. for raw data file naming)
TRES_PATTERN = re.compile(r"^(\d+)(h|min|d)$")  # temporal res (e.g. "1h", "15min")
DATE_PATTERN = re.compile(r"^\d{4}(-(0[1-9]|1[0-2])(-(0[1-9]|[12]\d|3[01]))?)?$")

# Map: the resolution's unit → its ISO 8601 duration, e.g. "15min" → "PT15M"
ISO_DURATIONS = {"min": "PT{}M", "h": "PT{}H", "d": "P{}D"}


def get_resolution(tres: str) -> tuple[pd.Timedelta, str]:
    """Read a raw data directory's temporal resolution.

    Args:
        tres (str): The directory's name, as DownloadTask names it, e.g. "1h", "15min".

    Returns:
        tuple[pd.Timedelta, str]: The time step (`step`) to compute with, and the
            resolution as an ISO 8601 duration (`tres_iso`, e.g. "PT1H", "PT15M"), as
            repository prefixes and STAC name it.

    Raises:
        InvalidError: If the name isn't a temporal resolution.
    """
    if not (match := TRES_PATTERN.fullmatch(tres)):
        raise InvalidError(
            f"'{tres}' isn't a temporal resolution such as '1h' or '15min'."
        )
    count, unit = match.groups()
    step = pd.Timedelta(int(count), unit="D" if unit == "d" else unit)  # 'd' deprecated
    return step, ISO_DURATIONS[unit].format(int(count))
