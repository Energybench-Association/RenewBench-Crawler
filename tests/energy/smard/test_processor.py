# tests/energy/smard/test_processor.py
"""Tests for the SMARD processor's operator-specific steps (the shared ones: s. utils)."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from rbc.coordinates.mappings import (
    SYSOP_CODE_COL,
    SYSOP_FUEL_COL,
    SYSOP_NAME_COL,
    SYSOP_REGION_COL,
)
from rbc.energy.smard.processor import SmardProcessor
from rbc.energy.utils.processing import EnergyProcessor
from rbc.utils.errors import DataStructureError
from rbc.utils.io import write_df_to_csv


@pytest.fixture
def proc(tmp_path: Path) -> SmardProcessor:
    """A SMARD processor (no coordinate finding), not publishing.

    Args:
        tmp_path (Path): Pytest-provided temporary directory.

    Returns:
        SmardProcessor: The processor.
    """
    return SmardProcessor(
        input_dir=Path(tmp_path, "raw", "smard"),
        resources_dir=Path(tmp_path, "resources"),
        output_dir=Path(tmp_path, "processed", "smard"),
        release="v0.1.0",
        publish_cfg=MagicMock(),  # not publishing: never read
        publish=False,
    )


def _blocks(**changes: list) -> pd.DataFrame:
    """Raw rows of three blocks in layout names, with their "id" (one hour each).

    Blocks: two of one series ('smard-6160', Lichterfelde: a CCGT's steam and gas turbine), and one
    pumped storage unit ('smard-2').

    Args:
        changes (list): Columns to replace, e.g. status=[...].

    Returns:
        pd.DataFrame: The rows.
    """
    df = pd.DataFrame(
        {
            "id": ["smard-6160", "smard-6160", "smard-2"],
            "production_id": [6160, 6160, 2],
            "block_id": ["SEE000000000001", "SEE000000000002", "BNA0002"],
            "block_code": ["11WD8XXXX0000001", "11WD8XXXX0000001", "11WD8XXXX000002X"],
            "plant_name": ["Kraftwerk Eins", "Kraftwerk Eins", "PSW Zwei"],
            "operator": ["A", "A", "B"],
            "fuel_type": ["Wärme", "Erdgas", "Pumpspeicher"],
            "generation_capacity": [115.0, 185.0, 300.0],
            "status": ["In Betrieb", "In Betrieb", "Netzreserve aufgrund § 13b EnWG"],
            "timestamp": ["2025-03-01T00:00:00+00:00"] * 3,
            "value": [10.0, 10.0, 0.0],
        }
    )
    return df.assign(**changes)


# ----------------------------------
# Tests: raw files
# ----------------------------------
def test_unknown_or_missing_status_raises(proc: SmardProcessor) -> None:
    """Failure path: a status the processor doesn't classify stops processing.

    Args:
        proc (SmardProcessor): The processor.
    """
    df = _blocks(status=["In Betrieb", "Im Bau", None])
    with pytest.raises(DataStructureError, match=r"\['<missing>', 'Im Bau'\]"):
        proc._clean_file(df, "2025-03")


def test_blocks_of_a_series_with_different_values_raise(proc: SmardProcessor) -> None:
    """Failure path: two blocks of one series must report the same values.

    Args:
        proc (SmardProcessor): The processor.
    """
    with pytest.raises(DataStructureError, match="smard-6160"):
        proc._clean_file(_blocks(value=[10.0, 11.0, 0.0]), "2025-03")


def test_zarr_rows_once_per_series_in_utc(proc: SmardProcessor) -> None:
    """Happy path: a series' blocks give one row, SMARD's UTC hours stay as they are.

    Args:
        proc (SmardProcessor): The processor.
    """
    out, review = proc._prepare_for_zarr(_blocks(), "2025-03")

    assert out.columns.tolist() == ["id", "timestamp", "value"]
    assert out["id"].tolist() == ["smard-6160", "smard-2"]
    assert out["timestamp"].tolist() == [pd.Timestamp("2025-03-01", tz="UTC")] * 2
    assert review == {}
    assert proc._last_generating == {"smard-6160": "2025-03"}  # smard-2 generated 0


def test_hours_outside_the_month_raise(proc: SmardProcessor) -> None:
    """Failure path: 2025-02-28 22:00 UTC is still February in German time.

    Args:
        proc (SmardProcessor): The processor.
    """
    df = _blocks(timestamp=["2025-02-28T22:00:00+00:00"] * 3)
    with pytest.raises(DataStructureError, match="outside the local month"):
        proc._prepare_for_zarr(df, "2025-03")


# ----------------------------------
# Tests: coordinates
# ----------------------------------
def test_own_coordinates_one_row_per_series(proc: SmardProcessor) -> None:
    """Happy path: a series' blocks are one EGE, named after plant and blocks.

    Args:
        proc (SmardProcessor): The processor.
    """
    raw = pd.DataFrame(
        {
            "production_id": [1, 1, 2],
            "block_id": ["SEE000000000001", "SEE000000000002", "BNA0002"],
            "plant_name": ["Kraftwerk Eins", "Kraftwerk Eins", "PSW Zwei"],
            "block_name": ["DT", "GT", "M1"],
            "fuel": ["Wärme", "Erdgas", "Pumpspeicher"],
            "state": ["Berlin", "Berlin", "Tirol"],
            "lat": [52.4, 52.4, 47.2],
            "lon": [13.3, 13.3, 11.0],
            "value": [1.0, 1.0, 1.0],
        }
    )
    write_df_to_csv(raw, Path(proc.input_dir, "1h", "2025-03"))
    proc._run_files = (Path(proc.input_dir, "1h", "2025-03.csv"),)

    out = proc._get_own_coordinates(pd.DataFrame())

    assert out[
        [SYSOP_CODE_COL, SYSOP_NAME_COL, SYSOP_FUEL_COL, SYSOP_REGION_COL]
    ].values.tolist() == [
        [1, "Kraftwerk Eins DT / GT", "Erdgas / Wärme", "Berlin"],
        [2, "PSW Zwei M1", "Pumpspeicher", "Tirol"],
    ]
    assert out[["lat", "lon"]].values.tolist() == [[52.4, 13.3], [47.2, 11.0]]


def test_own_coordinates_of_a_series_disagreeing_raise(proc: SmardProcessor) -> None:
    """Failure path: blocks of one series at two places can't be one EGE's point.

    Args:
        proc (SmardProcessor): The processor.
    """
    raw = pd.DataFrame(
        {
            "production_id": [1, 1],
            "block_id": ["a", "b"],
            "plant_name": ["P", "P"],
            "block_name": ["A", "B"],
            "fuel": ["Erdgas", "Erdgas"],
            "state": ["Berlin", "Berlin"],
            "lat": [52.4, 50.0],
            "lon": [13.3, 13.3],
        }
    )
    write_df_to_csv(raw, Path(proc.input_dir, "1h", "2025-03"))
    proc._run_files = (Path(proc.input_dir, "1h", "2025-03.csv"),)
    with pytest.raises(DataStructureError, match="different coordinates"):
        proc._get_own_coordinates(pd.DataFrame())


# ----------------------------------
# Tests: STAC fields
# ----------------------------------
@pytest.mark.parametrize(
    "last_generating, status",
    [
        ({"smard-2": "2024-04"}, "active"),  # within the 12 months up to 2025-03
        ({"smard-2": "2024-03"}, "inactive"),
        ({}, "inactive"),
    ],
)
def test_stac_fields(
    proc: SmardProcessor, last_generating: dict[str, str], status: str
) -> None:
    """Happy path: fuels, capacities, IDs, and a reserve unit's status by generation.

    Args:
        proc (SmardProcessor): The processor.
        last_generating (dict[str, str]): Each EGE's latest month with generation.
        status (str): The reserve unit's expected status.
    """
    proc._last_generating = {"smard-6160": "2025-03", **last_generating}
    proc._last_period = "2025-03"
    locators = pd.DataFrame({"id": ["smard-6160", "smard-2", "smard-3"]})

    fields = proc._get_stac_fields(locators, _blocks(), pd.Series(), pd.Series())

    one, two, three = (fields.loc[i] for i in ["smard-6160", "smard-2", "smard-3"])
    # a CCGT's steam turbine ('Wärme', mapped per EGE) and gas turbine: gas, summed
    assert (one["fuel_type"], one["generation_capacity"]) == ("gas", 300.0)
    assert one["status"] == "active"
    assert (one["eic"], one["facility_name"]) == ("11WD8XXXX0000001", "Kraftwerk Eins")
    assert pd.isna(one["mastr"])  # two MaStR units: none is the EGE's
    # pumped storage: storage power instead of generation capacity
    assert two["fuel_type"] == "storage"
    assert (two["storage_power"], pd.isna(two["generation_capacity"])) == (300.0, True)
    assert two["status"] == status
    assert two["eic"] == "11WD8XXXX000002X"
    assert pd.isna(two["mastr"])  # 'BNA...' isn't a MaStR number
    assert three.isna().all()  # an EGE without values


def test_stac_fuel_per_ege_unknown_raises(proc: SmardProcessor) -> None:
    """Failure path: 'Wärme' of an EGE without its own fuel stops processing.

    Args:
        proc (SmardProcessor): The processor.
    """
    df = _blocks(id=["smard-9", "smard-9", "smard-2"])
    with pytest.raises(DataStructureError, match="smard-9"):
        proc._get_stac_fields(
            pd.DataFrame({"id": ["smard-9"]}), df, pd.Series(), pd.Series()
        )


def test_own_ids(proc: SmardProcessor) -> None:
    """Happy path: SMARD's ID, the EIC code and the MaStR unit number.

    Args:
        proc (SmardProcessor): The processor.
    """
    df = pd.DataFrame(
        {
            SYSOP_CODE_COL: [1, 2],
            "eic": ["11WD8XXXX0000001", None],
            "mastr": ["SEE000000000001", None],
        }
    )
    ids = proc._get_own_ids(df)
    assert ids["smard"].tolist() == ["1", "2"]
    assert ids["eic"].iloc[0] == "11WD8XXXX0000001"
    assert ids["mastr"].iloc[0] == "SEE000000000001"
    assert ids["eic"].isna().tolist() == ids["mastr"].isna().tolist() == [False, True]


def test_run_keeps_its_files_and_starts_afresh(proc: SmardProcessor) -> None:
    """Happy path: a run's files are kept, the last run's generation forgotten.

    Args:
        proc (SmardProcessor): The processor.
    """
    proc._last_generating, proc._last_period = {"smard-1": "2025-03"}, "2025-03"
    run = MagicMock(files=(Path("2025-04.csv"),))
    with patch.object(EnergyProcessor, "_process_run") as base:
        proc._process_run(run)

    base.assert_called_once_with(run)
    assert proc._run_files == run.files
    assert (proc._last_generating, proc._last_period) == ({}, None)


def test_clean_file_keeps_known_rows(proc: SmardProcessor) -> None:
    """Happy path: rows with known statuses and agreeing blocks stay unchanged.

    Args:
        proc (SmardProcessor): The processor.
    """
    df = _blocks()
    out, review = proc._clean_file(df, "2025-03")
    assert out is df
    assert review == {}


def test_blocks_with_different_statuses_leave_it_unknown(
    proc: SmardProcessor,
) -> None:
    """Happy path: a series whose blocks disagree on status gets none.

    Args:
        proc (SmardProcessor): The processor.
    """
    proc._last_period = "2025-03"
    df = _blocks(status=["In Betrieb", "endgültig stillgelegt 2024", "In Betrieb"])
    statuses = proc._get_statuses(df)
    assert pd.isna(statuses["smard-6160"])
    assert statuses["smard-2"] == "active"
