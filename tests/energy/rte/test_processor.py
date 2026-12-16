# tests/energy/rte/test_processor.py
"""Tests for the RTE processor's operator-specific steps (the shared ones: s. utils)."""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from rbc.coordinates.mappings import SYSOP_CODE_COL
from rbc.energy.rte.processor import RteProcessor
from rbc.energy.utils import processing
from rbc.utils.errors import DataStructureError


@pytest.fixture
def proc(tmp_path: Path) -> RteProcessor:
    """An RTE processor without coordinate finding's resources, not publishing.

    Args:
        tmp_path (Path): Pytest-provided temporary directory.

    Returns:
        RteProcessor: The processor.
    """
    with patch.object(processing, "build_shared_resources", return_value=MagicMock()):
        return RteProcessor(
            input_dir=Path(tmp_path, "raw", "rte"),
            resources_dir=Path(tmp_path, "resources"),
            output_dir=Path(tmp_path, "processed", "rte"),
            release="v0.1.0",
            publish_cfg=MagicMock(),  # not publishing: never read
            publish=False,
        )


def _rows(spans: list[tuple[str, str]]) -> pd.DataFrame:
    """A raw CSV's rows as `_prepare_for_zarr` gets them (layout names, with "id").

    Args:
        spans (list[tuple[str, str]]): The rows' 'start_date' and 'end_date' (local time
            with UTC offset, as RTE gives them).

    Returns:
        pd.DataFrame: The rows of one EGE, 1 MW each.
    """
    return pd.DataFrame(
        {
            "id": "rte-17w1",
            "timestamp": [s for s, _ in spans],
            "end_date": [e for _, e in spans],
            "value": 1.0,
        }
    )


# ----------------------------------
# Tests: raw files
# ----------------------------------
def test_global_ids_are_the_eic_codes(proc: RteProcessor) -> None:
    """Happy path: a unit's ID is its EIC code, whatever its name.

    Args:
        proc (RteProcessor): The processor.
    """
    ids = proc._get_global_ids(
        codes=pd.Series(["17W100P100P00016", "17W000000918390N"]),
        names=pd.Series(["Pont-sur-Sambre", "BAYET MORANDES (LES)"]),
    )
    assert ids.tolist() == ["rte-17w100p100p00016", "rte-17w000000918390n"]


def test_unknown_or_missing_production_type_raises(proc: RteProcessor) -> None:
    """Failure path: a production type the processor doesn't classify stops processing.

    Args:
        proc (RteProcessor): The processor.
    """
    df = pd.DataFrame({"fuel_type": ["NUCLEAR", "ENERGY_STORAGE", "MARINE", None]})
    with pytest.raises(DataStructureError, match=r"\['<missing>', 'MARINE'\]"):
        proc._clean_file(df, "2025-07")


def test_offsets_place_every_hour_around_dst(proc: RteProcessor) -> None:
    """Happy path: RTE's UTC offsets give each hour its UTC start, DST changes included.

    On 2025-03-30 French clocks went from 02:00 (UTC+1) to 03:00 (UTC+2): RTE's hour
    01:00-03:00 lasts an hour. On 2025-10-26 they went back from 03:00 (UTC+2) to 02:00
    (UTC+1): RTE gives no value for the first 02:00-03:00 (UTC+2), so it stays missing.

    Args:
        proc (RteProcessor): The processor.
    """
    spring = _rows(
        [
            ("2025-03-30T01:00:00+01:00", "2025-03-30T03:00:00+02:00"),
            ("2025-03-30T03:00:00+02:00", "2025-03-30T04:00:00+02:00"),
        ]
    )
    autumn = _rows(
        [
            ("2025-10-26T01:00:00+02:00", "2025-10-26T02:00:00+02:00"),
            ("2025-10-26T02:00:00+01:00", "2025-10-26T03:00:00+01:00"),
        ]
    )

    out, review = proc._prepare_for_zarr(spring, "2025-03")
    assert out.columns.tolist() == ["id", "timestamp", "value"]
    assert out["timestamp"].tolist() == [
        pd.Timestamp("2025-03-30 00:00", tz="UTC"),
        pd.Timestamp("2025-03-30 01:00", tz="UTC"),
    ]
    assert review == {}

    out, _ = proc._prepare_for_zarr(autumn, "2025-10")
    assert out["timestamp"].tolist() == [
        pd.Timestamp("2025-10-25 23:00", tz="UTC"),
        pd.Timestamp("2025-10-26 01:00", tz="UTC"),  # 00:00 UTC: no value from RTE
    ]


@pytest.mark.parametrize(
    "spans, month, match",
    [
        (  # a half-hour interval
            [("2025-07-01T00:00:00+02:00", "2025-07-01T00:30:00+02:00")],
            "2025-07",
            "aren't an hour long",
        ),
        (  # local 2025-08-01 00:00, in the next month's file
            [("2025-08-01T00:00:00+02:00", "2025-08-01T01:00:00+02:00")],
            "2025-07",
            "outside the local month",
        ),
    ],
)
def test_hours_that_cant_be_placed_raise(
    proc: RteProcessor, spans: list[tuple[str, str]], month: str, match: str
) -> None:
    """Failure path: intervals not an hour long, or outside the file's month, raise.

    Args:
        proc (RteProcessor): The processor.
        spans (list[tuple[str, str]]): The rows' 'start_date' and 'end_date'.
        month (str): The month the file holds.
        match (str): The expected error message part.
    """
    with pytest.raises(DataStructureError, match=match):
        proc._prepare_for_zarr(_rows(spans), month)


# ----------------------------------
# Tests: STAC fields
# ----------------------------------
def test_stac_fuels_keep_the_latest_production_type(proc: RteProcessor) -> None:
    """Happy path: a converted unit has its latest type (no hybrid), storage is storage.

    Args:
        proc (RteProcessor): The processor.
    """
    df_ege_sysop = pd.DataFrame(
        {
            "id": ["rte-a", "rte-b", "rte-a", "rte-c", "rte-d", "rte-f"],
            "eic_code": ["A", "B", "A", "C", "D", "F"],
            "fuel_type": [
                "FOSSIL_HARD_COAL",
                "HYDRO_PUMPED_STORAGE",
                "BIOMASS",  # rte-a converted from coal
                "WIND_OFFSHORE",
                "ENERGY_STORAGE",
                "OTHER",  # RTE states no type
            ],
        }
    )
    locators = pd.DataFrame(
        {"id": ["rte-a", "rte-b", "rte-c", "rte-d", "rte-e", "rte-f"]}
    )

    fields = proc._get_stac_fields(
        locators, df_ege_sysop, pd.Series(dtype=object), pd.Series(dtype=float)
    )

    assert fields.index.tolist() == locators["id"].tolist()
    assert fields[["fuel_type", "fuel_subtype"]].fillna("-").values.tolist() == [
        ["biomass", "-"],
        ["storage", "-"],
        ["wind", "offshore"],
        ["storage", "-"],
        ["-", "-"],  # without values: unknown
        ["unknown", "-"],
    ]
    assert fields["hybrid_fuel_types"].isna().all()


def test_own_ids_are_rte_and_eic(proc: RteProcessor) -> None:
    """Happy path: the EIC code is given as both the RTE ID and the EIC code.

    Args:
        proc (RteProcessor): The processor.
    """
    df = pd.DataFrame({SYSOP_CODE_COL: ["17W100P100P00016"], "match_method": [None]})
    ids = processing.entity_ids(df, own=proc._get_own_ids(df))
    assert json.loads(ids.iloc[0]) == {
        "rte": "17W100P100P00016",
        "eic": "17W100P100P00016",
    }
