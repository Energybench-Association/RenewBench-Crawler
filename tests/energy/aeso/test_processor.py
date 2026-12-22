# tests/energy/aeso/test_processor.py
"""Tests for the AESO processor's operator-specific steps (the shared ones: s. utils)."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from shapely.geometry import MultiPoint

from rbc.energy.aeso import processor
from rbc.energy.aeso.processor import AesoProcessor
from rbc.energy.utils import processing
from rbc.utils.errors import DataStructureError

T0, T1 = pd.to_datetime(["2020-06-01 06:00", "2020-07-01 06:00"], utc=True)
LOCATION_DATA = pd.DataFrame(
    {
        "id": ["AFG1", "BOW1", "SD6"],
        "name": ["APF Athabasca", "Bow River Hydro", "Sundance #6"],
        "operator": ["Alberta Pacific", "TransAlta", "TransAlta"],
        "lat": [54.92, 51.15, 53.51],  # BOW1: its sites' mean
        "lon": [-112.86, -114.6, -114.56],
        "geometry": [None, MultiPoint([(-115.0, 51.1), (-114.2, 51.2)]), None],
    }
)


@pytest.fixture
def proc(tmp_path: Path) -> AesoProcessor:
    """An AESO processor with fixed location data, without coordinate finding's resources.

    Args:
        tmp_path (Path): Pytest-provided temporary directory.

    Returns:
        AesoProcessor: The processor.
    """
    with (
        patch.object(processing, "build_shared_resources", return_value=MagicMock()),
        patch.object(
            processor,
            "AesoLocator",
            return_value=MagicMock(df=LOCATION_DATA),
        ),
    ):
        return AesoProcessor(
            input_dir=Path(tmp_path, "raw", "aeso"),
            resources_dir=Path(tmp_path, "resources"),
            output_dir=Path(tmp_path, "processed", "aeso"),
            release="v0.1.0",
            publish_cfg=MagicMock(),  # not publishing: never read
            publish=False,
        )


def _rows(mst: list[str], mpt: list[str]) -> pd.DataFrame:
    """A raw CSV's rows as `_prepare_for_zarr` gets them (layout names, with "id").

    Args:
        mst (list[str]): The rows' 'Date (MST)' (renamed to "timestamp").
        mpt (list[str]): The rows' 'Date (MPT)'.

    Returns:
        pd.DataFrame: The rows, 1 MW each.
    """
    return pd.DataFrame(
        {"id": "aeso-a", "timestamp": mst, "Date (MPT)": mpt, "value": 1.0}
    )


# ----------------------------------
# Tests: raw files
# ----------------------------------
def test_mst_is_utc_minus_7_through_dst_changes(proc: AesoProcessor) -> None:
    """Happy path: MST times give UTC directly, also across the clocks' changes.

    On 2020-11-01, the local clock (MPT) shows 01:00 twice; MST tells them apart.

    Args:
        proc (AesoProcessor): The processor.
    """
    df = _rows(
        mst=["2020-11-01 00:00", "2020-11-01 01:00", "2020-11-01 02:00"],
        mpt=["2020-11-01 01:00", "2020-11-01 01:00", "2020-11-01 02:00"],
    )
    out, kept_out = proc._prepare_for_zarr(df, "2020-11")

    assert out["timestamp"].tolist() == [
        pd.Timestamp("2020-11-01 07:00", tz="UTC"),
        pd.Timestamp("2020-11-01 08:00", tz="UTC"),
        pd.Timestamp("2020-11-01 09:00", tz="UTC"),
    ]
    assert kept_out == {}


@pytest.mark.parametrize(
    "mst, mpt, month, match",
    [
        (["2020-06-01 00:00"], ["2020-06-01 00:00"], "2020-06", "disagree"),  # MDT
        (["2020-06-30 23:00"], ["2020-07-01 00:00"], "2020-06", "outside the month"),
    ],
)
def test_times_that_cant_be_placed_raise(
    proc: AesoProcessor, mst: list[str], mpt: list[str], month: str, match: str
) -> None:
    """Failure path: MST and MPT disagreeing, or a time outside the file's month raise.

    Args:
        proc (AesoProcessor): The processor.
        mst (list[str]): The rows' 'Date (MST)'.
        mpt (list[str]): The rows' 'Date (MPT)'.
        month (str): The month the file holds.
        match (str): The expected error message part.
    """
    with pytest.raises(DataStructureError, match=match):
        proc._prepare_for_zarr(_rows(mst, mpt), month)


# ----------------------------------
# Tests: coordinates
# ----------------------------------
def test_own_coordinates_from_the_location_data(proc: AesoProcessor) -> None:
    """Happy path: names lose their code, listed assets get their point (and sites).

    Args:
        proc (AesoProcessor): The processor.
    """
    df = pd.DataFrame(
        {
            "Asset Short Name": ["AFG1", "BOW1", "SD1", "WPT1"],
            "Asset Name": [
                "AFG1 APF Athabasca",
                "BOW1 Bow River Hydro",
                "SD1 Sundance #1",
                "Wapiti WPT1",  # no code in front: kept
            ],
        }
    )
    out = proc._get_own_coordinates(df).set_index("Asset Short Name")

    assert out["Asset Name"].tolist() == [
        "APF Athabasca",
        "Bow River Hydro",
        "Sundance #1",
        "Wapiti WPT1",
    ]
    assert out["official.lat"].notna().to_dict() == {
        "AFG1": True,
        "BOW1": True,  # several sites: their mean point
        "SD1": False,  # retired, not listed
        "WPT1": False,
    }
    assert out.loc["AFG1", "official.match_method"] == "official_id_exact"
    assert (out["official.region"] == "Alberta").all()
    # kept for `_get_stac_fields`
    assert out.loc["BOW1", "official.geometry"] == LOCATION_DATA.at[1, "geometry"]
    assert out.loc["AFG1", "official.operator"] == "Alberta Pacific"


# ----------------------------------
# Tests: STAC fields
# ----------------------------------
def test_stac_fields(proc: AesoProcessor) -> None:
    """Happy path: per variant: name, fuels and capacity, its official operator and sites.

    A file counts with its first row's values, not a change within it.

    Args:
        proc (AesoProcessor): The processor.
    """
    raw = [  # id, since, name, capacity, fuel, subfuel
        ("aeso-afg1", T0, "AFG1 APF Athabasca", 131.0, "OTHER", "Wood/Refuse"),
        ("aeso-afg1", T0, "AFG1 Renamed", 140.0, "GAS", "SIMPLE_CYCLE"),  # mid-file
        ("aeso-bow1", T0, "BOW1 Bow River Hydro", 320.0, "HYDRO", "HYDRO"),
        ("aeso-sd5", T0, "SD5 Sundance #5", 353.0, "COAL", "COAL"),
        ("aeso-sd6", T0, "SD6 Sundance #6", 401.0, "COAL", "COAL"),
        ("aeso-sd6", T1, "SD6 Sundance #6", 401.0, "DUAL FUEL", "DUAL FUEL"),  # later
        ("aeso-bat", T0, "BAT Battery", 20.0, "ENERGY STORAGE", "ENERGY STORAGE"),
        ("aeso-srl1", T0, "SRL1 Swan Hills Geothermal", 21.0, "OTHER", "Composite"),
    ]
    df_ege_sysop = pd.DataFrame(
        raw,
        columns=[
            "id",
            "since",
            "Asset Name",
            "generation_capacity",
            "fuel_type",
            "fuel_subtype",
        ],
    )
    ids = list(dict.fromkeys(r[0] for r in raw))
    codes = ["AFG1", "BOW1", "SD5", "SD6", "BAT", "SRL1"]
    official = LOCATION_DATA.set_index("id").reindex(codes)
    df_ege_locators = pd.DataFrame(
        {
            "id": ids,
            "sysop.code": codes,
            "entity_name": ["-"] * len(ids),
            "lat": [54.92, 51.15, 53.511, 53.512, 50.0, 54.7],
            "lon": [-112.86, -114.6, -114.561, -114.562, -113.0, -115.4],
            "match_method": ["official_id_exact", "official_id_exact", *["x"] * 4],
            "official.operator": official["operator"].to_numpy(),
            "official.geometry": official["geometry"].to_numpy(),
            "sibling_of": [None, None, None, None, "Sundance #6", None],
        }
    )
    df_ege_locators.loc[4, "official.operator"] = "TransAlta"  # BAT: its donor's
    active_periods = pd.Series({i: {"2020-06"} for i in ids}, dtype=object)
    totals = pd.Series(1.0, index=ids)

    out = proc._get_stac_fields(df_ege_locators, df_ege_sysop, active_periods, totals)
    later = out.loc[("aeso-sd6", T1)]
    out = out.xs(T0, level="since")  # each EGE's first variant

    assert out.loc["aeso-afg1", "entity_name"] == "APF Athabasca"
    assert out.loc["aeso-afg1", "operator"] == "Alberta Pacific"
    assert pd.isna(out.loc["aeso-sd5", "operator"])  # not in today's location data
    assert pd.isna(out.loc["aeso-bat", "operator"])  # a sibling's is its donor's
    assert out.loc["aeso-afg1", "fuel_type"] == "biomass"
    assert out.loc["aeso-sd6", "fuel_type"] == "coal"
    assert later["hybrid_fuel_types"] == ["coal", "gas"]  # a variant of its own
    assert (later["entity_type"], later["operator"]) == ("group", "TransAlta")
    assert out.loc["aeso-srl1", "hybrid_fuel_types"] == ["gas", "geothermal"]
    assert pd.isna(out.loc["aeso-bat", "generation_capacity"])
    assert out.loc["aeso-bat", "storage_power"] == 20.0
    assert out["entity_type"].fillna("-").to_dict() == {
        "aeso-afg1": "-",  # default later (s. STAC_DEFAULTS)
        "aeso-bow1": "portfolio",
        "aeso-sd5": "group",
        "aeso-sd6": "group",
        "aeso-bat": "-",
        "aeso-srl1": "-",
    }
    assert (
        out.loc["aeso-bow1", "geometry"] == LOCATION_DATA.at[1, "geometry"]
    )  # its sites
    assert out.loc["aeso-sd5", "facility_name"] == "Sundance"
