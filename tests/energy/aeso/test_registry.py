# tests/energy/aeso/test_registry.py
"""Tests for AESO's generation unit registry: the layer's download, cache and assets."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from requests import exceptions
from shapely.geometry import MultiPoint

from rbc.energy.aeso import registry
from rbc.energy.aeso.registry import AesoCoordinateRegistry
from rbc.energy.utils.downloading import MAX_RETRIES
from rbc.utils.errors import DataStructureError


# ----------------------------------
# Fixtures
# ----------------------------------
def _feature(asset_id: str, lat: float, lon: float, operator: str = "Op") -> dict:
    """One unit as the layer returns it.

    Args:
        asset_id (str): Its asset's ID, e.g. "AFG1".
        lat (float): Its latitude.
        lon (float): Its longitude.
        operator (str): Its pool participant. Defaults to "Op".

    Returns:
        dict: The layer's feature.
    """
    return {
        "attributes": {
            "Asset_ID": asset_id,
            "Asset_Name": f"Plant {asset_id}",
            "Asset_Type": "Wind",
            "Pool_Parti": operator,
            "Planning_A": "48-Empress",
        },
        "geometry": {"x": lon, "y": lat},
    }


def _response(features: list[dict], more: bool = False) -> MagicMock:
    """A successful response holding one page of features.

    Args:
        features (list[dict]): The page's features.
        more (bool): Whether the layer has more pages.

    Returns:
        MagicMock: Stand-in for a `requests.Response`.
    """
    response = MagicMock()
    response.json.return_value = {"features": features, "exceededTransferLimit": more}
    return response


def _units(*units: tuple[str, float | None, float | None]) -> pd.DataFrame:
    """Registry units as cached.

    Args:
        *units (tuple[str, float | None, float | None]): Each unit's asset ID, lat, lon.

    Returns:
        pd.DataFrame: The units, with the registry's columns.
    """
    return pd.DataFrame(
        [
            {
                "asset_id": a,
                "asset_name": f"Plant {a}",
                "asset_type": "Wind",
                "pool_participant": "Op",
                "planning_area": "48-Empress",
                "lat": lat,
                "lon": lon,
            }
            for a, lat, lon in units
        ]
    )


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip the waits between retries.

    Args:
        monkeypatch (pytest.MonkeyPatch): Pytest-provided monkeypatch fixture.
    """
    monkeypatch.setattr(registry.time, "sleep", lambda _: None)


# ----------------------------------
# Tests: assets
# ----------------------------------
def test_units_on_one_site_give_their_assets_mean_point() -> None:
    """Happy path: an asset's units close together give one point, their mean."""
    out = AesoCoordinateRegistry._combine_by_asset(
        _units(("A", 50.0, -112.0), ("A", 50.002, -112.0), ("B", 51, -113))
    )
    a = out.set_index("id").loc["A"]
    assert (a["lat"], a["lon"]) == (pytest.approx(50.001), pytest.approx(-112.0))
    assert a["geometry"] is None


def test_units_on_several_sites_also_give_their_sites() -> None:
    """Happy path: units further apart than MAX_SITE_KM are several sites (MultiPoint).

    Their mean point stays, as the sign for coordinate finding that the registry has them.
    """
    out = AesoCoordinateRegistry._combine_by_asset(
        _units(("BOW1", 51.0, -114.0), ("BOW1", 51.2, -115.0))
    )
    bow = out.set_index("id").loc["BOW1"]
    assert (bow["lat"], bow["lon"]) == (pytest.approx(51.1), pytest.approx(-114.5))
    assert bow["geometry"].equals(MultiPoint([(-114.0, 51.0), (-115.0, 51.2)]))


def test_points_outside_aesos_grid_are_dropped() -> None:
    """Failure path: a broken point (e.g. swapped lat/lon) gives the asset no point."""
    out = AesoCoordinateRegistry._combine_by_asset(_units(("A", -112.0, 50.0)))
    assert pd.isna(out.loc[0, "lat"])


def test_asset_with_several_operators_gets_none() -> None:
    """Failure path: units of one asset naming different pool participants: unknown."""
    units = _units(("A", 50.0, -112.0), ("A", 50.0, -112.0))
    units.loc[1, "pool_participant"] = "Other"
    assert pd.isna(AesoCoordinateRegistry._combine_by_asset(units).loc[0, "operator"])


# ----------------------------------
# Tests: download & cache
# ----------------------------------
def test_download_collects_every_page_and_is_cached(tmp_path: Path) -> None:
    """Happy path: all pages are read, the cache holds the units as delivered.

    Args:
        tmp_path (Path): Pytest-provided temporary directory (the cache dir).
    """
    pages = [
        _response([_feature("A", 50.0, -112.0)], more=True),
        _response([_feature("B", 51.0, -113.0)]),
    ]
    with patch.object(registry.requests, "get", side_effect=pages) as get:
        aeso_registry = AesoCoordinateRegistry(cache_dir=tmp_path)

    assert get.call_args_list[1].kwargs["params"]["resultOffset"] == 1
    assert aeso_registry.df_registry["id"].tolist() == ["A", "B"]
    cached = pd.read_csv(next(tmp_path.glob("generation_units_*.csv")))
    assert len(cached) == 2 and "geometry" not in cached.columns

    with patch.object(registry.requests, "get") as get:
        AesoCoordinateRegistry(cache_dir=tmp_path)  # from cache
    get.assert_not_called()


def test_download_gives_up_after_all_retries(tmp_path: Path) -> None:
    """Failure path: a request still failing after MAX_RETRIES retries raises.

    Args:
        tmp_path (Path): Pytest-provided temporary directory (the cache dir).
    """
    with (
        patch.object(
            registry.requests, "get", side_effect=exceptions.ConnectionError
        ) as get,
        pytest.raises(exceptions.ConnectionError),
    ):
        AesoCoordinateRegistry(cache_dir=tmp_path)
    assert get.call_count == MAX_RETRIES + 1


@pytest.mark.parametrize(
    "body",
    [{"error": {"code": 400}}, {"features": [{"attributes": {}}]}],
    ids=["error_response", "missing_field"],
)
def test_changed_structure_raises(tmp_path: Path, body: dict) -> None:
    """Failure path: an error or a feature without the expected fields raises.

    Args:
        tmp_path (Path): Pytest-provided temporary directory (the cache dir).
        body (dict): The layer's response body.
    """
    response = MagicMock()
    response.json.return_value = body
    with (
        patch.object(registry.requests, "get", return_value=response),
        pytest.raises(DataStructureError, match="AESO registry"),
    ):
        AesoCoordinateRegistry(cache_dir=tmp_path)
