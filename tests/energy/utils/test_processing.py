# tests/energy/utils/test_processing.py
"""Tests for the energy processors' shared base and output layout."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from loguru import logger
from shapely.geometry import Point

from rbc.energy.aemo.mappings import OPERATOR_INFO as AEMO_OPERATOR_INFO
from rbc.energy.utils.load import Run
from rbc.energy.utils.processing import (
    STAC_COLS,
    SYSOP_CODE_COL,
    SYSOP_NAME_COL,
    EnergyProcessor,
)
from rbc.publish.providers import (
    GEM,
    NATURAL_EARTH,
    OSM,
    OSMPP,
    PPM,
    Link,
    Provider,
)
from rbc.utils.errors import DataStructureError

# ----------------------------------
# Fixtures
# ----------------------------------
START = pd.Timestamp("2024-01-01 03:00", tz="UTC")  # a local midnight, e.g. UTC-3
OWN = Provider("Operator: plant map", "https://example.org/map")


T0, T1, T2 = pd.to_datetime(
    ["2024-01-01 03:00", "2024-02-01 03:00", "2024-03-01 03:00"], utc=True
)


class MockProcessor(EnergyProcessor):
    """A dummy child class to test EnergyProcessor logic directly."""

    DATASET = MagicMock(sysop="aemo")
    TZ = "America/Sao_Paulo"
    OPERATOR_INFO = AEMO_OPERATOR_INFO
    EXTRA_EGE_COLUMNS = ["unit_status_id"]

    def _prepare_for_zarr(
        self, df_eg: pd.DataFrame, period: str
    ) -> tuple[pd.DataFrame, dict[str, pd.DataFrame]]:
        """Dummy method to test EnergyProcessor._prepare_for_zarr function.

        Args:
            df_eg (pd.DataFrame): A raw file's rows.
            period (str): The file's period.

        Returns:
            tuple[pd.DataFrame, dict[str, pd.DataFrame]]: The rows as given, no review.
        """
        return df_eg, {}

    def _get_stac_fields(
        self,
        df_ege_locators: pd.DataFrame,
        df_ege_sysop: pd.DataFrame,
        active_periods: pd.Series,
        totals: pd.Series,
    ) -> pd.DataFrame:
        """Dummy method to test EnergyProcessor._get_stac_fields function.

        Args:
            df_ege_locators (pd.DataFrame): The EGEs with their coordinates.
            df_ege_sysop (pd.DataFrame): The operator's EGE rows.
            active_periods (pd.Series): The EGEs' active periods.
            totals (pd.Series): The EGEs' totals.

        Returns:
            pd.DataFrame: No fields for any EGE.
        """
        return pd.DataFrame(index=pd.MultiIndex.from_tuples([], names=["id", "since"]))


@pytest.fixture
def init_args(tmp_path: Path) -> dict:
    """Creates a basic setup with a temporary directory that doesn't publish.

    Args:
        tmp_path (Path): Path to the temporary directory.

    Returns:
        dict: initialization arguments.
    """
    return {
        "input_dir": Path(tmp_path, "raw"),
        "resources_dir": Path(tmp_path, "resources"),
        "output_dir": Path(tmp_path, "processed"),
        "release": "v0.1.0",
        "publish_cfg": MagicMock(),  # not publishing: never read
        "publish": False,
    }


@pytest.fixture
def processor(init_args: dict) -> MockProcessor:
    """Fixture to create an instance of EnergyProcessor.

    Args:
        init_args (dict): Arguments used to initialize an EnergyProcessor instance.

    Returns:
        MockProcessor: Instance of the mock EnergyProcessor child class.
    """
    return MockProcessor(**init_args)


def get_global_ids(codes: list, names: list | None = None) -> pd.Series:
    """Give EGEs their global IDs, as the MockProcessor ("aemo") does.

    Args:
        codes (list): The EGEs' codes (None for missing).
        names (list | None, optional): Their names. Defaults to none.

    Returns:
        pd.Series: The EGEs' global IDs.
    """
    names = names or [None] * len(codes)
    return MockProcessor._get_global_ids(
        pd.Series(codes), pd.Series(names, dtype="string")
    )


# ----------------------------------
# Tests - EnergyProcessor
# ----------------------------------
class TestEnergyProcessorInit:
    """Tests for EnergyProcessor initialization and setup."""

    def test_initialization_columns_from_operator_info(
        self, processor: MockProcessor
    ) -> None:
        """Happy path: the operator's column roles give the renames and per-EGE columns.

        Args:
            processor (MockProcessor): Instance of the MockProcessor class.
        """
        assert (processor.country, processor.region) == ("Australia", None)
        assert processor.column_mapping == {
            "timestamp": "timestamp",
            "value": "value",
            "unit_fueltech_id": "fuel_type",
        }
        assert processor.ege_sysop_columns == [
            "unit_code",
            "unit_status_id",
            "fuel_type",
        ]

    @pytest.mark.parametrize("attribute", ["DATASET", "TZ", "OPERATOR_INFO"])
    def test_initialization_missing_class_attribute(
        self, init_args: dict, attribute: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Failure path: a subclass that doesn't set all class attributes fails to build.

        Args:
            init_args (dict): Arguments used to initialize an EnergyProcessor instance.
            attribute (str): The class attribute the subclass doesn't set.
            monkeypatch (pytest.MonkeyPatch): Removes the attribute for this test only.
        """
        monkeypatch.delattr(MockProcessor, attribute)

        with pytest.raises(TypeError, match=attribute):
            MockProcessor(**init_args)

    @pytest.mark.parametrize("role", ["time_col", "value_col"])
    def test_initialization_missing_column_role(
        self, init_args: dict, role: str
    ) -> None:
        """Failure path: an OPERATOR_INFO without a time or value column fails to build.

        Args:
            init_args (dict): Arguments used to initialize an EnergyProcessor instance.
            role (str): The column role OPERATOR_INFO lacks.
        """
        info = {k: v for k, v in MockProcessor.OPERATOR_INFO.items() if k != role}
        with patch.object(MockProcessor, "OPERATOR_INFO", info):
            with pytest.raises(TypeError, match=role):
                MockProcessor(**init_args)

    @pytest.mark.parametrize(
        "defaults",
        [{"entity_type": "plant"}, {"fuel_type": "solar"}],
        ids=["value_the_field_lacks", "field_without_vocabulary"],
    )
    def test_initialization_incorrect_stac_defaults(
        self, init_args: dict, defaults: dict[str, str]
    ) -> None:
        """Failure path: a default the field can't take fails when the processor is built.

        Args:
            init_args (dict): Arguments used to initialize an EnergyProcessor instance.
            defaults (dict[str, str]): The processor's STAC defaults.
        """
        with patch.object(MockProcessor, "STAC_DEFAULTS", defaults):
            with pytest.raises(ValueError, match="Incorrect STAC default"):
                MockProcessor(**init_args)


class TestEnergyProcessorProcessData:
    """Tests for the processing entrypoint over all runs."""

    def test_process_data(self, processor: MockProcessor) -> None:
        """Happy path: Run per subfolder (e.g. tres) and all runs' EGEs combined on one map.

        Args:
            processor (MockProcessor): Instance of the MockProcessor class.
        """
        runs = [
            Run(sysop="aemo", name=name, zone=None, files=(), df=pd.DataFrame())
            for name in ("1h", "5min")
        ]
        df_1h = pd.DataFrame({"name": ["Plant A"]})
        df_5min = pd.DataFrame({"name": ["Plant B"]})

        with (
            patch("rbc.energy.utils.processing.load_runs", return_value=runs),
            patch.object(processor, "_process_run", side_effect=[df_1h, df_5min]),
            patch("rbc.energy.utils.processing.build_map") as mock_map,
        ):
            processor.process_data()

        mock_map.assert_called_once()
        dfs = mock_map.call_args.args[0]
        assert len(dfs) == 2 and dfs[0] is df_1h and dfs[1] is df_5min
        assert mock_map.call_args.kwargs["labels"] == ["aemo_1h", "aemo_5min"]


class TestEnergyProcessorPrepareForStac:
    """Tests for the STAC data's layout, fields and defaults."""

    def test_prepare_for_stac_same_layout_for_every_operator(
        self, processor: MockProcessor
    ) -> None:
        """Happy path: STAC data has the layout's columns, empty where not provided.

        So every operator's output has the same columns, whatever it reports; columns
        outside the layout (e.g. one only `_get_own_ids` reads) are dropped. The name is
        the raw rows' (AEMO's "unit_code").

        Args:
            processor (MockProcessor): Instance of the MockProcessor class.
        """
        df_ege_locators = pd.DataFrame(
            {"id": ["a"], SYSOP_NAME_COL: ["SOL A"], SYSOP_CODE_COL: ["1"]}
        )
        df_ege_sysop = pd.DataFrame(
            {"id": ["a"], "since": [T0], "unit_code": ["SOLA1"]}
        )
        fields = pd.DataFrame(
            {"fuel_type": ["solar"], "ceg": ["X"]},
            index=pd.MultiIndex.from_tuples([("a", T0)], names=["id", "since"]),
        )
        empty_series = pd.Series(dtype=object)
        none_series = pd.Series([None])

        with (
            patch.object(processor, "_get_stac_fields", return_value=fields),
            patch("rbc.energy.utils.processing.geometries", return_value=none_series),
        ):
            df_stac = processor._prepare_for_stac(
                df_ege_locators, df_ege_sysop, empty_series, empty_series
            )

        assert list(df_stac.columns) == STAC_COLS
        row = df_stac.loc[0]
        row_vals = ["a", T0, "SOLA1", "solar"]
        assert row[["id", "since", "entity_name", "fuel_type"]].tolist() == row_vals
        assert pd.isna(row["operator"])

    def test_prepare_for_stac_defaults_in_empty_fields(
        self, processor: MockProcessor
    ) -> None:
        """Happy path: a STAC default fills an EGE's empty field, not one the hook gave.

        An EGE without raw rows keeps coordinate finding's name.

        Args:
            processor (MockProcessor): Instance of the MockProcessor class.
        """
        df_ege_locators = pd.DataFrame(
            {
                "id": ["a", "b", "c"],  # c: no fields at all
                SYSOP_NAME_COL: ["A", "B", "C"],
                SYSOP_CODE_COL: ["1", "2", "3"],
            }
        )
        df_ege_sysop = pd.DataFrame(
            {"id": ["a", "b"], "since": [T0, T0], "unit_code": ["A", "B"]}
        )
        fields = pd.DataFrame(
            {"entity_type": ["portfolio", None]},
            index=pd.MultiIndex.from_tuples(
                [("a", T0), ("b", T0)], names=["id", "since"]
            ),
        )
        defaults = {"entity_type": "facility", "measurement_type": "gross_output"}
        empty_series = pd.Series(dtype=object)
        none_series = pd.Series([None] * 3)

        with (
            patch.object(processor, "STAC_DEFAULTS", defaults),
            patch.object(processor, "_get_stac_fields", return_value=fields),
            patch("rbc.energy.utils.processing.geometries", return_value=none_series),
        ):
            df_stac = processor._prepare_for_stac(
                df_ege_locators, df_ege_sysop, empty_series, empty_series
            )

        assert df_stac["entity_type"].tolist() == ["portfolio", "facility", "facility"]
        assert set(df_stac["measurement_type"]) == {"gross_output"}
        assert df_stac["status"].isna().all()  # no default: stays empty
        assert df_stac["entity_name"].tolist() == ["A", "B", "C"]

    def test_prepare_for_stac_variants_merge_unless_split_cols_change(
        self, processor: MockProcessor
    ) -> None:
        """Happy path: an EGE's variants merge where none of STAC_SPLIT_COLS changes.

        A name spelled differently (same normalized) or a new capacity don't start an
        Item; the merged variant starts at the first's "since", with the later's values.
        A new fuel does, and a new name with it in the same file is still one Item.

        Args:
            processor (MockProcessor): Instance of the MockProcessor class.
        """
        df_ege_locators = pd.DataFrame(
            {"id": ["a"], SYSOP_NAME_COL: ["SOL A"], SYSOP_CODE_COL: ["1"]}
        )
        df_ege_sysop = pd.DataFrame(
            {
                "id": ["a"] * 3,
                "since": [T0, T1, T2],
                "unit_code": ["SOL A", "Sol-A", "A"],
            }
        )
        fields = pd.DataFrame(
            {
                "fuel_type": ["solar", "solar", "hybrid"],
                "hybrid_fuel_types": [None, None, ["solar", "storage"]],
                "generation_capacity": [10.0, 12.0, 15.0],
            },
            index=pd.MultiIndex.from_tuples(
                [("a", T0), ("a", T1), ("a", T2)], names=["id", "since"]
            ),
        )
        empty_series = pd.Series(dtype=object)
        none_series = pd.Series([None] * 2)

        with (
            patch.object(processor, "_get_stac_fields", return_value=fields),
            patch("rbc.energy.utils.processing.geometries", return_value=none_series),
        ):
            df_stac = processor._prepare_for_stac(
                df_ege_locators, df_ege_sysop, empty_series, empty_series
            )

        cols = ["since", "entity_name", "fuel_type", "generation_capacity"]
        assert df_stac[cols].values.tolist() == [
            [T0, "Sol-A", "solar", 12.0],
            [T2, "A", "hybrid", 15.0],
        ]

    def test_prepare_for_stac_variant_twice_raises(
        self, processor: MockProcessor
    ) -> None:
        """Failure path: fields giving a variant two rows raise, rather than two Items one ID.

        Args:
            processor (MockProcessor): Instance of the MockProcessor class.
        """
        df_ege_locators = pd.DataFrame({"id": ["a"], SYSOP_NAME_COL: ["SOL A"]})
        fields = pd.DataFrame(
            {"fuel_type": ["solar", "wind"]},
            index=pd.MultiIndex.from_tuples([("a", T0)] * 2, names=["id", "since"]),
        )
        empty_series = pd.Series(dtype=object)

        with patch.object(processor, "_get_stac_fields", return_value=fields):
            with pytest.raises(ValueError, match="1 EGE variants more than one row"):
                processor._prepare_for_stac(
                    df_ege_locators, pd.DataFrame(), empty_series, empty_series
                )


class TestEnergyProcessorGetSources:
    """Tests for crediting the providers and pages an EGE's STAC Items use."""

    @pytest.mark.parametrize(
        "method, lat, geometry, expected",
        [
            ("gem_name_fuzzy", -33.0, None, [GEM]),
            ("ppdb_sibling", -33.0, None, [OSMPP]),  # the donor's locator
            ("official_id_exact", -33.0, None, [OWN]),
            ("official_id_exact", None, Point(0, 0), [OWN]),
            ("unmatched", None, None, [NATURAL_EARTH]),  # gets a polygon
        ],
        ids=["gem", "sibling", "official", "own_geometry", "no_point"],
    )
    def test_get_providers(
        self,
        processor: MockProcessor,
        method: str,
        lat: float | None,
        geometry: Point | None,
        expected: list[Provider],
    ) -> None:
        """Happy path: an EGE's providers are those of its location.

        Args:
            processor (MockProcessor): Instance of the MockProcessor class.
            method (str): How coordinate finding located the EGE.
            lat (float | None): Its latitude, if located.
            geometry (Point | None): The operator's own geometry, if any.
            expected (list[Provider]): The expected providers.
        """
        df_ege = pd.DataFrame(
            {"match_method": [method], "lat": [lat], "geometry": [geometry]}
        )
        with patch.object(MockProcessor, "LOCATION_PROVIDER", OWN):
            assert processor._get_providers(df_ege) == [expected]

    def test_get_providers_without_location_provider(
        self, processor: MockProcessor
    ) -> None:
        """Happy path: own locations need no provider if they're from the raw data itself.

        Args:
            processor (MockProcessor): Instance of the MockProcessor class.
        """
        df_ege = pd.DataFrame({"match_method": ["official_id_exact"], "lat": [-33.0]})
        assert processor._get_providers(df_ege) == [[]]

    def test_get_links(self, processor: MockProcessor) -> None:
        """Happy path: an EGE links its page in GEM or OSM and its manual fuel's pages.

        Args:
            processor (MockProcessor): Instance of the MockProcessor class.
        """
        cited = [Link("Owner", title="Plant", url="https://example.org/a")]
        df_ege = pd.DataFrame(
            {
                "match_method": ["gem_name_fuzzy", "ppdb_name_fuzzy", "unmatched"],
                "gem.name": ["A", "B", None],
                "gem.url": ["https://www.gem.wiki/A", "https://www.gem.wiki/B", None],
                "ppdb.name": [None, "B", None],
                "ppdb.id": [None, "way/5", None],
                "fuel_links": [cited, None, None],
            }
        )
        gem = Link(GEM.name, title="A", url="https://www.gem.wiki/A")
        osm = Link(OSM.name, title="B", url="https://www.openstreetmap.org/way/5")
        assert processor._get_links(df_ege) == [
            {"Location": [gem], "Fuel type": cited},
            {"Location": [osm]},  # the page of the locator used, not of all matches
            {},
        ]

    def test_get_sources_entsoe_pipeline(self, processor: MockProcessor) -> None:
        """Happy path: the "entsoe" pipeline's plant database is PPM, which has no pages.

        Args:
            processor (MockProcessor): Instance of the MockProcessor class.
        """
        df_ege = pd.DataFrame(
            {"match_method": ["ppdb_id_exact"], "lat": [50.0], "ppdb.id": ["123"]}
        )
        with patch.dict(processor.OPERATOR_INFO, {"pipeline": "entsoe"}):
            assert processor._get_providers(df_ege) == [[PPM]]
            assert processor._get_links(df_ege) == [{}]


class TestEnergyProcessorOfficialLocator:
    """Tests for joining the operator's official locator."""

    def test_add_official_loc_columns_matches_all_id_formats(
        self, processor: MockProcessor
    ) -> None:
        """Happy path: an ID matches however it was read (28, 28.0, '28', 'AFG1 ').

        The code column is left as is, so the output keeps the IDs the operator wrote.

        Args:
            processor (MockProcessor): Instance of the MockProcessor class.
        """
        processor.df_official = pd.DataFrame(
            {"id": [28, 29, "AFG1"], "name": ["A", "B", "C"]}
        )
        processor.code_col = "code"
        df = pd.DataFrame({"code": [28.0, "29", "AFG1 ", None]})

        out = processor._add_official_loc_columns(df, ["name"])

        assert out["official.name"].tolist()[:3] == ["A", "B", "C"]
        assert pd.isna(out.loc[3, "official.name"])  # no ID=no match, not missing one's
        assert out["code"].tolist()[:3] == [28.0, "29", "AFG1 "]

    def test_add_official_loc_columns_without_locator_raises(
        self, processor: MockProcessor
    ) -> None:
        """Failure path: an operator without an official locator has no columns to join.

        Args:
            processor (MockProcessor): Instance of the MockProcessor class.
        """
        with pytest.raises(TypeError, match="no official locator"):
            processor._add_official_loc_columns(pd.DataFrame({"code": ["1"]}), [])


# ----------------------------------
# Tests - EnergyProcessor helper methods
# ----------------------------------
class TestEnergyProcessorGlobalIds:
    """Tests for the EGEs' global IDs."""

    def test_get_global_ids_same_in_every_run(self) -> None:
        """Happy path: an EGE's global ID depends on its own key, not on the other EGEs.

        So an EGE added later neither changes the existing IDs nor takes one of them.
        """
        first = get_global_ids(["116", "BESS BETA"])
        later = get_global_ids(["2", "BESS BETA", "116"])

        assert first.tolist() == [later[2], later[1]] == ["aemo-116", "aemo-bess-beta"]
        assert later.nunique() == 3

    def test_get_global_ids_differ_between_operators(self) -> None:
        """Happy path: the same key of two operators gives two IDs, unique across all."""
        aemo_id = get_global_ids(["1"])[0]
        with patch.object(MockProcessor, "DATASET", MagicMock(sysop="ons")):
            ons_id = get_global_ids(["1"])[0]

        assert aemo_id != ons_id

    @pytest.mark.parametrize(
        "code, name, key",
        [
            (116.0, "HE ANTUCO", "116"),
            ("116", "HE ANTUCO [NO_MOSTRAR]", "116"),
            ("AMBA", "ANGRA I", "AMBA"),  # e.g. ONS
            ("48W000000ABC1234", "UNIT 1", "48W000000ABC1234"),  # e.g. ENTSO-E's EIC
            (None, "BESS BETA", "BESS BETA"),
        ],
    )
    def test_get_global_ids_by_code_else_name(
        self, code: float | str | None, name: str, key: str
    ) -> None:
        """Happy path: an EGE's global ID is keyed by its code as text, else by its name.

        Both tables are written with these IDs, so they have to agree however a numeric code
        was read (116, 116.0, '116'), and a code that isn't a number is a code all the same.

        Args:
            code (float | str | None): The EGE's code, as read.
            name (str): Its name.
            key (str): The key its global ID should derive from.
        """
        assert get_global_ids([code], [name]).tolist() == get_global_ids([key]).tolist()

    def test_get_global_ids_without_codes(self) -> None:
        """Happy path: an operator without codes gets the same IDs in both tables.

        Its Zarr rows have no code column (codes=None), its STAC rows an empty one.
        """
        names = ["BESS Beta", "HE Antuco"]
        zarr_ids = MockProcessor._get_global_ids(None, pd.Series(names, dtype="string"))
        assert zarr_ids.tolist() == get_global_ids([None, None], names).tolist()

    def test_get_global_ids_missing_without_key(self) -> None:
        """Failure path: an EGE without a key gets no ID, rather than a shared one."""
        assert get_global_ids(["1", None]).isna().tolist() == [False, True]

    def test_get_global_ids_same_raises(self) -> None:
        """Failure path: two keys written the same way raise, so no two EGEs share an ID."""
        with pytest.raises(ValueError, match="share the ID 'aemo-bess-beta'"):
            get_global_ids(["BESS Beta", "BESS-BETA"])


class TestEnergyProcessorChecks:
    """Tests for the checks on the Zarr rows and totals."""

    def test_check_zarr_rows(self) -> None:
        """Happy path: each EGE's steps on the grid pass, also outside the file's period.

        CEN reports the hour a DST change repeats in the next day's file, so the period is
        left to the operator's own check.
        """
        times = ["2024-01-01 02:00", "2024-01-01 03:00", "2024-01-01 04:00"]
        df_zarr = pd.DataFrame(
            {
                "id": ["a", "a", "b"],
                "timestamp": pd.to_datetime(times, utc=True),
                "value": 1.0,
            }
        )
        EnergyProcessor._check_zarr_rows(
            df_zarr, start=START, step=pd.Timedelta(hours=1)
        )

    @pytest.mark.parametrize(
        "ids, times, message",
        [
            ([None, "a"], ["2024-01-01 03:00", "2024-01-01 03:00"], "out an EGE ID"),
            (["a", "a"], ["2024-01-01 03:00", "2024-01-01 03:30"], "off the time grid"),
            (["a", "a"], ["2024-01-01 03:00", None], "missing"),
            (["a", "a"], ["2024-01-01 04:00", "2024-01-01 04:00"], "given twice"),
        ],
        ids=["no_id", "off_grid", "missing", "twice"],
    )
    def test_check_zarr_rows_invalid(
        self, ids: list[str | None], times: list[str | None], message: str
    ) -> None:
        """Failure path: a missing ID, or a step off the grid, missing or twice raises.

        Args:
            ids (list[str | None]): The rows' EGE IDs.
            times (list[str | None]): Their UTC timestamps.
            message (str): The expected error message part.
        """
        df_zarr = pd.DataFrame(
            {"id": ids, "timestamp": pd.to_datetime(times, utc=True), "value": 1.0}
        )
        with pytest.raises(DataStructureError, match=message):
            EnergyProcessor._check_zarr_rows(
                df_zarr, start=START, step=pd.Timedelta(hours=1)
            )

    def test_check_totals_equal_totals(self) -> None:
        """Happy path: totals equal up to float rounding pass silently."""
        EnergyProcessor._check_totals(
            pd.Series({"a": 0.1 + 0.2, "b": 5.0}), pd.Series({"a": 0.3, "b": 5.0})
        )

    def test_check_totals_lost_values(self) -> None:
        """Failure path: an EGE whose values shrank or vanished raises with its ID."""
        with pytest.raises(ValueError, match="2 EGEs"):
            EnergyProcessor._check_totals(
                pd.Series({"a": 3.0, "b": 5.0}), pd.Series({"a": 2.0})
            )


class TestEnergyProcessorReporting:
    """Tests for the review files and logs on EGEs left out."""

    def test_write_review(self, processor: MockProcessor) -> None:
        """Happy path: each review file gets its rows from all files, empty ones none.

        Args:
            processor (MockProcessor): Instance of the MockProcessor class.
        """
        rows = pd.DataFrame({"id": ["a"], "value": [1.0]})
        processor._write_review(
            {"repeated_hour_rows": [rows, rows], "skipped": [rows.iloc[:0]]}, run="1h"
        )

        review = Path(processor.output_dir, "review")
        assert [f.name for f in review.iterdir()] == ["repeated_hour_rows_1h.csv"]
        assert len(pd.read_csv(Path(review, "repeated_hour_rows_1h.csv"))) == 2

    @pytest.mark.parametrize(
        "zarr_ids, stac_ids, errors",
        [
            ({"a", "b"}, ["a", "b"], []),
            ({"a", "b"}, ["a"], ["1 EGEs are in the Zarr data but", "['b']"]),
            ({"a"}, ["a", "b"], ["1 EGEs have a STAC record but", "['b']"]),
        ],
        ids=["matching_ids", "extra_zarr_without_stac", "extra_stac_without_zarr"],
    )
    def test_log_unjoined_ids(
        self, zarr_ids: set[str], stac_ids: list[str], errors: list[str]
    ) -> None:
        """Happy & failure path: an ID only one of the Zarr and STAC data has is logged.

        Args:
            zarr_ids (set[str]): The distinct IDs in the Zarr data.
            stac_ids (list[str]): The IDs in the STAC data.
            errors (list[str]): The expected error's start and the IDs it names, empty
                if none is expected.
        """
        captured_logs: list[str] = []
        sink_id = logger.add(lambda msg: captured_logs.append(msg.record["message"]))
        try:
            EnergyProcessor._log_unjoined_ids(zarr_ids, pd.Series(stac_ids))
        finally:
            logger.remove(sink_id)

        assert len(captured_logs) == (1 if errors else 0)
        if errors:
            assert captured_logs[0].startswith(errors[0])
            assert captured_logs[0].endswith(errors[1])
