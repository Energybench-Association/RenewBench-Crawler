# tests/energy/utils/test_spatial.py
"""Tests for the shared location helpers."""

import pytest

from rbc.energy.utils.spatial import get_distance_km


class TestGetDistanceKM:
    """Tests for the `get_distance_km` helper function."""

    a = (50.0, -112.0)  # first coordinate (lat, lon)

    @pytest.mark.parametrize(
        "b, distance",
        [
            ((50.0, -112.0), 0.0),
            ((51.0, -112.0), 111.19),
        ],
        ids=["same_location", "111km_apart"],
    )
    def test_distance_km(self, b: tuple[float, float], distance: float) -> None:
        """Happy path: Distance is calculated correctly by get_distance_km function.

        Args:
            b (tuple[float, float]): Second coordinate (lat, lon) to compare to "a".
            distance (float): Distance between "a" and "b" in km, to 2 decimals.
        """
        assert get_distance_km(self.a, b) == pytest.approx(distance, abs=0.01)

    @pytest.mark.parametrize("missing", [None, float("nan")])
    def test_distance_km_without_a_coordinate_is_none(
        self, missing: float | None
    ) -> None:
        """Failure path: A missing coordinate gives no distance (rather than NaN / an error).

        Args:
            missing (float | None): The missing value.
        """
        assert get_distance_km(self.a, (missing, -112.0)) is None
