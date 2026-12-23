# tests/utils/test_temporal.py
"""Tests for the shared period and resolution handling."""

import pandas as pd
import pytest

from rbc.utils.errors import InvalidError
from rbc.utils.temporal import get_resolution


class TestGetResolution:
    """Tests for the `get_resolution` helper function."""

    @pytest.mark.parametrize(
        "tres, step, tres_iso",
        [
            ("1h", pd.Timedelta(hours=1), "PT1H"),
            ("15min", pd.Timedelta(minutes=15), "PT15M"),
            ("5min", pd.Timedelta(minutes=5), "PT5M"),
            ("30min", pd.Timedelta(minutes=30), "PT30M"),
            ("1d", pd.Timedelta(days=1), "P1D"),
        ],
        ids=["1h", "15min", "5min", "30min", "1d"],
    )
    def test_get_resolution(self, tres: str, step: pd.Timedelta, tres_iso: str) -> None:
        """Happy path: A raw data dir's name returns the time step and its ISO 8601 duration.

        Args:
            tres (str): The dir's name, as DownloadTask names it.
            step (pd.Timedelta): The expected time step.
            tres_iso (str): The expected ISO 8601 duration.
        """
        assert get_resolution(tres) == (step, tres_iso)

    def test_get_resolution_raises_on_other_names(self) -> None:
        """Failure path: A directory name that isn't a temporal resolution raises."""
        with pytest.raises(InvalidError, match="isn't a temporal resolution"):
            get_resolution("hourly")
