# tests/energy/cen/test_processor.py
"""Tests for the CEN processor: CEN's own official coordinates and the processing run."""

import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock, patch

import icechunk as ic
import pandas as pd
import pytest
import xarray as xr
from shapely.geometry import Polygon

from rbc.config.schema import PublishConfig, PublishLsdf, PublishS3
from rbc.coordinates.mappings import SYSOP_NAME_COL
from rbc.coordinates.pipelines import SharedResources
from rbc.coordinates.resources.natural_earth import RegionRegistry
from rbc.energy.cen import processor
from rbc.energy.cen.mappings import CONFIG_COL, OPERATOR_INFO
from rbc.energy.cen.processor import LOCATION_DATA_COLUMNS, CenProcessor
from rbc.energy.utils import processing
from rbc.energy.utils.temporal import get_period_bounds
from rbc.utils.errors import DataStructureError, MissingDataError

NAME_COL = OPERATOR_INFO["name_col"]
CODE_COL = OPERATOR_INFO["code_col"]
RELEASE = "v0.1.0"
PUBLISH_CFG = PublishConfig(
    route="s3",
    url_public="https://data.example.org",
    lsdf={"dst_dir_data": "/lsdf/data", "dst_dir_inbox": "/lsdf/inbox"},
    s3={
        "url_endpoint": "https://s3.example.org",
        "url_stac_api": "https://stac.example.org",
    },
)
# Stand-in polygons of a region and of the country
REGION = Polygon([(-71, -38), (-70, -38), (-70, -37)])
COUNTRY = Polygon([(-75, -55), (-66, -55), (-66, -17)])


# ----------------------------------
# Fixtures
# ----------------------------------
@pytest.fixture
def location_data() -> pd.DataFrame:
    """CEN's location data as `CenLocator` hands it over (API names, lat/lon added).

    Returns:
        pd.DataFrame: Four EGEs, the last one without coordinates.
    """
    return pd.DataFrame(
        {
            "id_central": [1, 2, 3, 4],
            "central": ["TER ALPHA", "PMGD PFV DOÑA RUBENA", "HE QUILLECO", "PE GAMMA"],
            "tipo_tecnologia": ["Termoeléctrica", "Solar", "Hidroeléctrica", "Eólica"],
            "estado": ["Operativa"] * 4,
            "comuna": ["Renca", "Pencahue", "Quilleco", "Taltal"],
            "region": ["Metropolitana de Santiago", "Maule", "Biobío", "Antofagasta"],
            "lat": [-33.4, -35.4, -37.4, None],
            "lon": [-70.7, -71.8, -71.9, None],
        }
    )


@pytest.fixture
def make_processor(
    tmp_path: Path, location_data: pd.DataFrame
) -> Callable[..., CenProcessor]:
    """Factory for processors whose location data and shared resources are stand-ins.

    Args:
        tmp_path (Path): Pytest-provided temporary directory.
        location_data (pd.DataFrame): CEN's location data, as handed over.

    Returns:
        Callable[..., CenProcessor]: Builds a processor, optionally with a region registry.
    """

    def _make(
        region_reg: RegionRegistry | None = None,
        publish_cfg: PublishConfig = PUBLISH_CFG,
        publish: bool = False,
        periods: list[str] | None = None,
    ) -> CenProcessor:
        shared = SharedResources(
            gem_loc=None,
            ppdb_loc=None,
            osm_loc=None,
            region_reg=region_reg,
            eic_reg=None,
        )
        with (
            patch.object(
                processor,
                "CenLocator",
                return_value=SimpleNamespace(df=location_data),
            ),
            patch.object(processing, "build_shared_resources", return_value=shared),
        ):
            return CenProcessor(
                token="token",
                input_dir=Path(tmp_path, "raw", "cen"),
                resources_dir=Path(tmp_path, "resources"),
                output_dir=Path(tmp_path, "processed", "cen"),
                release=RELEASE,
                publish_cfg=publish_cfg,
                publish=publish,
                periods=periods,
            )

    return _make


@pytest.fixture
def cen(make_processor: Callable[..., CenProcessor]) -> CenProcessor:
    """A processor whose location data and shared resources are stand-ins.

    Args:
        make_processor (Callable[..., CenProcessor]): The processor factory.

    Returns:
        CenProcessor: The processor, with its STAC field definers.
    """
    return make_processor()


def _region_reg(levels: dict[str, str]) -> RegionRegistry:
    """A region registry classifying each official point by its region's name only.

    Args:
        levels (dict[str, str]): Map of region → classification ("within_borders" else).

    Returns:
        RegionRegistry: The stand-in.
    """
    return cast(
        RegionRegistry,
        SimpleNamespace(
            classify_match=lambda country, region, coord: levels.get(
                region, "within_borders"
            ),
            geometry=lambda country, region=None: REGION if region else COUNTRY,
        ),
    )


def _ege_rows(*rows: tuple[float | None, str | None]) -> pd.DataFrame:
    """A run's distinct EGE rows, given as (code, name).

    Args:
        *rows (tuple[float | None, str | None]): The EGEs' codes and names.

    Returns:
        pd.DataFrame: The rows, in CEN's own column names.
    """
    return pd.DataFrame(
        {
            CODE_COL: [code for code, _ in rows],
            NAME_COL: [name for _, name in rows],
            "tipo_tecnologia": "Térmica",
            "subtipo_tecnologia": None,
        }
    )


def _gid(key: str) -> str:
    """The global ID of a test EGE.

    Args:
        key (str): Its CEN ID as text, else its name.

    Returns:
        str: Its global ID.
    """
    return CenProcessor._get_global_ids(pd.Series([key]), pd.Series([key]))[0]


def _raw_row(
    opreal: int,
    code: float | None,
    name: str,
    timestamp: str,
    generation: float,
    capacity: float,
    owner: str | None,
    fuel: str,
    subfuel: str | None,
) -> dict:
    """One raw row of CEN generation data (one configuration and hour).

    Args:
        opreal (int): The configuration's ID ('id_opreal').
        code (float | None): The plant's ID ('id_central'), missing for batteries.
        name (str): The plant's name ('central').
        timestamp (str): The hour's start ('fecha_hora').
        generation (float): The configuration's generation in MW ('gen_real_mw').
        capacity (float): The configuration's capacity in MW ('potencia_maxima').
        owner (str | None): The plant's owner ('propietario').
        fuel (str): Its technology ('tipo_tecnologia').
        subfuel (str | None): Its technology subtype ('subtipo_tecnologia'), if any.

    Returns:
        dict: The row, in CEN's own column names.
    """
    return {
        "id_opreal": opreal,
        CODE_COL: code,
        NAME_COL: name,
        "gen_real_mw": generation,
        "fecha_hora": timestamp,
        "hora": int(timestamp[11:13]) + 1,
        "potencia_maxima": capacity,
        "propietario": owner,
        "tipo_tecnologia": fuel,
        "subtipo_tecnologia": subfuel,
    }


def _write_raw(raw_dir: Path) -> None:
    """Write two days of raw CEN data, covering each way CEN reports an EGE (2 hours each).

    - TER ALPHA (ID 1): two configurations producing at once, one row repeated exactly,
      another repeated with the plant details of a later download
    - BESS BETA (no ID): a battery, discharging and charging, both reported positive
    - PE GAMMA (ID 4): one configuration, a status marker in its name, its capacity
      raised on the second day

    Args:
        raw_dir (Path): The operator's raw "1h" directory.
    """
    raw_dir.mkdir(parents=True)
    for day, gamma_capacity in (("2024-01-01", 30.0), ("2024-01-02", 32.0)):
        rows = []
        for hour in ("00:00:00", "01:00:00"):
            ts = f"{day} {hour}"
            rows += [
                _raw_row(
                    10, 1.0, "TER ALPHA", ts, 5.0, 50.0, "GEN SA", "Térmica", "Diésel"
                ),
                _raw_row(
                    11, 1.0, "TER ALPHA", ts, 7.0, 55.0, "GEN SA", "Térmica", "GLP"
                ),
                _raw_row(
                    20, None, "BESS BETA", ts, 4.0, 10.0, None, "BESS", "Inyección"
                ),
                _raw_row(21, None, "BESS BETA", ts, 3.0, 10.0, None, "BESS", "Retiro"),
                _raw_row(
                    40,
                    4.0,
                    "PE GAMMA [NO_MOSTRAR]",
                    ts,
                    2.0,
                    gamma_capacity,
                    "VIENTO SA",
                    "Eólica",
                    None,
                ),
            ]
        rows.append(rows[0])  # CEN repeats some rows exactly
        rows.append({**rows[1], "propietario": "GEN SPA"})  # or with later details
        pd.DataFrame(rows).to_csv(Path(raw_dir, f"{day}.csv"), index=False)


def _skip(*_args: object) -> None:
    """Stand in for full STAC validation (tested in tests/publish, as it fetches schemas).

    Args:
        *_args (object): The records that would be validated.
    """


@pytest.fixture
def processed(make_processor: Callable, tmp_path: Path) -> tuple[Path, MagicMock]:
    """Process the two days of raw CEN data.

    Args:
        make_processor (Callable): Factory for processors.
        tmp_path (Path): Pytest-provided temporary directory.

    Returns:
        tuple[Path, MagicMock]: The output directory, and the (mocked) map builder.
    """
    _write_raw(Path(tmp_path, "raw", "cen", "1h"))
    with (
        patch.object(processing, "build_map") as mock_map,
        patch.object(processing, "validate", _skip),
    ):
        make_processor(region_reg=_region_reg({})).process_data()
    return Path(tmp_path, "processed", "cen"), mock_map


# ----------------------------------
# Tests: the location data
# ----------------------------------
def test_location_data_columns_renamed(make_processor: Callable) -> None:
    """Happy path: the location data keeps the API's names in its cache, the processor its own.

    Args:
        make_processor (Callable): Factory for processors.
    """
    proc = make_processor()
    assert set(LOCATION_DATA_COLUMNS.values()) <= set(proc.df_official.columns)


# ----------------------------------
# Tests: official coordinates
# ----------------------------------
def test_get_own_coordinates_become_official(make_processor: Callable) -> None:
    """Happy path: an EGE found by ID gets the location data's point as official coordinates.

    EGEs without official coordinates (or without an ID) are kept with empty ones, for
    the pipeline to match.

    Args:
        make_processor (Callable): Factory for processors.
    """
    df = _ege_rows((1.0, "TER ALPHA"), (4.0, "PE GAMMA"), (None, "BESS BETA"))

    out = make_processor()._get_own_coordinates(df).set_index(NAME_COL)

    assert out.at["TER ALPHA", "official.lat"] == -33.4
    assert out.at["TER ALPHA", "official.match_method"] == "official_id_exact"
    assert out.loc[["PE GAMMA", "BESS BETA"], "official.lat"].isna().all()
    assert out.loc[["PE GAMMA", "BESS BETA"], "official.match_method"].isna().all()
    assert out.at["TER ALPHA", "official.region"] == "Metropolitana de Santiago"
    assert "official.name" not in out.columns  # only needed for the name check


@pytest.mark.parametrize(
    "cen_name, code",
    [
        ("TER ALPHA [NO_MOSTRAR]", 1.0),  # a marker the location data doesn't carry
        ("PMGD PVF DOÑA RUBENA", 2.0),  # a typo: ratio 95
    ],
)
def test_get_own_coordinates_match_stays_if_alike_names(
    make_processor: Callable, cen_name: str, code: float
) -> None:
    """Happy path: names differing only by a marker or a typo still confirm the ID.

    Args:
        make_processor (Callable): Factory for processors.
        cen_name (str): CEN's name for the EGE.
        code (float): Its ID.
    """
    out = make_processor()._get_own_coordinates(_ege_rows((code, cen_name)))
    assert out.loc[0, "official.lat"] == pytest.approx(-33.4 if code == 1 else -35.4)


def test_get_own_coordinates_one_alike_name_is_enough(make_processor: Callable) -> None:
    """Happy path: an ID is doubted only if none of its name variants is alike enough.

    Args:
        make_processor (Callable): Factory for processors.
    """
    df = _ege_rows((3.0, "HE QUILLECO"), (3.0, "HE RUCUE"))

    out = make_processor()._get_own_coordinates(df)

    assert out["official.lat"].notna().all()


def test_get_own_coordinates_match_removed_if_unlike_names(
    make_processor: Callable,
) -> None:
    """Happy path: an ID whose names differ loses its official point, on all its rows.

    The ID link is doubtful then: trusting its point could place the EGE where another
    plant is. Its unnamed rows lose it too, or the dedupe could pick one of them.

    Args:
        make_processor (Callable): Factory for processors.
    """
    df = _ege_rows((3.0, "HE RUCUE"), (3.0, None), (1.0, "TER ALPHA"))

    out = make_processor()._get_own_coordinates(df)

    assert out.loc[out[CODE_COL] == 3.0, "official.lat"].isna().all()
    assert out.loc[out[CODE_COL] == 3.0, "official.match_method"].isna().all()
    assert out.loc[out[CODE_COL] == 1.0, "official.lat"].notna().all()


@pytest.mark.parametrize("level, kept", [("mismatch", False), ("within_bounds", True)])
def test_get_own_coordinates_match_removed_if_outside_region(
    make_processor: Callable, level: str, kept: bool
) -> None:
    """Happy path: an official point clearly outside its own region is dropped.

    The record contradicts itself then (e.g. a mislabeled UTM zone put PFV TUTUVEN
    544 km away). A point just over the border (within the buffer) is kept.

    Args:
        make_processor (Callable): Factory for processors.
        level (str): How the stand-in classifies the point in "Biobío".
        kept (bool): Whether the point should be kept.
    """
    proc = make_processor(region_reg=_region_reg({"Biobío": level}))
    df = _ege_rows((3.0, "HE QUILLECO"), (1.0, "TER ALPHA"))

    out = proc._get_own_coordinates(df).set_index(NAME_COL)

    lat = out.at["HE QUILLECO", "official.lat"]
    assert lat == -37.4 if kept else pd.isna(lat)
    assert out.at["TER ALPHA", "official.lat"] == -33.4


def test_get_own_coordinates_match_kept_if_no_region(make_processor: Callable) -> None:
    """Happy path: without a region registry, official points aren't region-checked.

    Args:
        make_processor (Callable): Factory for processors.
    """
    out = make_processor(region_reg=None)._get_own_coordinates(
        _ege_rows((3.0, "HE QUILLECO"))
    )
    assert out.loc[0, "official.lat"] == -37.4


# ----------------------------------
# Tests: STAC fields
# ----------------------------------
def test_stac_fields_take_no_status_from_a_sibling(cen: CenProcessor) -> None:
    """Edge case: a sibling's official columns are its donor's, so its status isn't used.

    Args:
        cen (CenProcessor): The processor.
    """
    df_ege_locators = pd.DataFrame(
        {
            "id": ["cen-1", "cen-bess-alpha"],
            SYSOP_NAME_COL: ["TER ALPHA", "BESS ALPHA"],
            "official.status": ["Operativa", "Operativa"],  # the sibling's: its donor's
            "sibling_of": [None, "TER ALPHA"],
        }
    )
    df_ege_sysop = pd.DataFrame(
        {
            "id": ["cen-1", "cen-bess-alpha"],
            CONFIG_COL: [10, 20],
            "operator": ["GEN SA", None],
            "generation_capacity": [50.0, 10.0],
            "fuel_type": ["Térmica", "BESS"],
            "fuel_subtype": ["Diésel", "Inyección"],
        }
    )

    out = cen._get_stac_fields(
        df_ege_locators,
        df_ege_sysop,
        active_periods=pd.Series(dtype=object),
        totals=pd.Series(dtype=float),
    )

    assert out.loc["cen-1", "status"] == "active"
    assert pd.isna(out.loc["cen-bess-alpha", "status"])


# ----------------------------------
# Tests: the processing run
# ----------------------------------
def _store(out_dir: Path) -> xr.Dataset:
    """Open the release's local repository at its tag.

    Args:
        out_dir (Path): The processed data directory.

    Returns:
        xr.Dataset: The release's generation data.
    """
    path = Path(out_dir, "icechunk", "energy", "cen", "PT1H", "repository")
    repo = ic.Repository.open(ic.local_filesystem_storage(str(path)))
    session = repo.readonly_session(tag=RELEASE)
    return xr.open_zarr(session.store, consolidated=False).load()


def _items(out_dir: Path) -> dict[str, dict]:
    """Read the release's STAC Items, by ID.

    Args:
        out_dir (Path): The processed data directory.

    Returns:
        dict[str, dict]: The Items.
    """
    folder = Path(out_dir, "stac", "cen-pt1h__v0.1.0", "items")
    return {p.stem: json.loads(p.read_text()) for p in folder.glob("*.json")}


def test_store_and_stac_ids_join(processed: tuple[Path, MagicMock]) -> None:
    """Happy path: the repository and the STAC Items describe the same EGEs, by ID.

    The repository's IDs come from coordinate finding, its values from the raw rows.

    Args:
        processed (tuple[Path, MagicMock]): The output directory and the map builder.
    """
    out_dir, _ = processed
    ds = _store(out_dir)

    assert set(ds["entity_id"].values) == set(_items(out_dir))
    assert ds["values"].notnull().any("time").all()


def test_generation_is_each_eges_net_output(processed: tuple[Path, MagicMock]) -> None:
    """Happy path: one value per EGE and UTC hour, every local hour kept.

    A plant's configurations producing at once are summed, a repeated row counts once,
    and a battery's charging (reported positive) is subtracted: the net output.

    Args:
        processed (tuple[Path, MagicMock]): The output directory and the map builder.
    """
    out_dir, _ = processed
    ds = _store(out_dir)

    first_hour = ds["values"].sel(time="2024-01-01T03:00")  # 00:00 local, UTC-3
    assert dict(zip(ds["entity_id"].values, first_hour.values.tolist())) == {
        _gid("1"): 12.0,
        _gid("4"): 2.0,
        _gid("BESS BETA"): 1.0,
    }
    assert ds["values"].attrs["units"] == "MW"
    assert int(ds["values"].notnull().sum()) == 3 * 4  # 3 EGEs, 2 hours on 2 days


def test_items_describe_each_ege_once(processed: tuple[Path, MagicMock]) -> None:
    """Happy path: one Item per EGE, in the energy extension's terms.

    Args:
        processed (tuple[Path, MagicMock]): The output directory and the map builder.
    """
    out_dir, mock_map = processed
    items = _items(out_dir)

    assert sorted(items) == sorted([_gid("1"), _gid("4"), _gid("BESS BETA")])
    props = [it["properties"] for it in items.values()]
    assert {p["energy:entity_type"] for p in props} == {"facility"}
    assert {p["energy:measurement_type"] for p in props} == {"gross_output"}
    assert mock_map.call_args.kwargs["labels"] == ["cen_1h"]


def test_item_values(processed: tuple[Path, MagicMock]) -> None:
    """Happy path: each EGE's own values, as far as CEN provides them.

    - capacity: unknown for a plant with several generating configurations, a battery's
      one generating configuration's as storage power, and the latest a plant reported
    - status: a marker in the name overrides the location data's, and is dropped from the
      name; both mapped to STAC's vocabulary
    - fuel: mapped to STAC's vocabulary, several fuels making a hybrid
    - operator: CEN gives batteries none
    - entity IDs: CEN's own, where CEN gives one

    Args:
        processed (tuple[Path, MagicMock]): The output directory and the map builder.
    """
    items = _items(processed[0])
    alpha, gamma, beta = (items[_gid(k)]["properties"] for k in ("1", "4", "BESS BETA"))

    assert "energy:generation_capacity" not in alpha
    assert beta["energy:storage_power"] == 10.0
    assert "energy:generation_capacity" not in beta
    assert gamma["energy:generation_capacity"] == 32.0

    assert alpha["energy:status"] == "active"  # the location data's "Operativa"
    assert gamma["energy:status"] == "decommissioned"  # "[NO_MOSTRAR]" overrides it
    assert gamma["energy:entity_name"] == "PE GAMMA"

    assert alpha["energy:fuel_type"] == "hybrid"
    assert alpha["energy:hybrid_fuel_types"] == ["gas", "oil"]
    assert (beta["energy:fuel_type"], gamma["energy:fuel_type"]) == ("storage", "wind")

    assert alpha["energy:operator"] == "GEN SA"
    assert "energy:operator" not in beta
    assert gamma["energy:entity_ids"] == {"cen": "4"}
    assert "energy:entity_ids" not in beta


def test_item_locations(processed: tuple[Path, MagicMock]) -> None:
    """Happy path: each EGE placed as precisely as its location is known.

    Args:
        processed (tuple[Path, MagicMock]): The output directory and the map builder.
    """
    items = _items(processed[0])
    alpha, gamma, beta = (items[_gid(k)] for k in ("1", "4", "BESS BETA"))

    assert alpha["geometry"] == {"type": "Point", "coordinates": [-70.7, -33.4]}
    assert alpha["bbox"] == [-70.7, -33.4, -70.7, -33.4]
    # in the location data without coordinates, but with its region; else the country
    assert gamma["bbox"] == list(REGION.bounds)
    assert beta["bbox"] == list(COUNTRY.bounds)


def test_items_span_their_data_and_point_at_it(
    processed: tuple[Path, MagicMock],
) -> None:
    """Happy path: an Item's time span is its data's, its asset the release's snapshot.

    Args:
        processed (tuple[Path, MagicMock]): The output directory and the map builder.
    """
    out_dir, _ = processed
    item = _items(out_dir)[_gid("4")]
    data = item["assets"]["data"]
    repo = ic.Repository.open(ic.local_filesystem_storage(data["href"]))

    assert item["properties"]["start_datetime"] == "2024-01-01T03:00:00Z"
    assert item["properties"]["end_datetime"] == "2024-01-02T05:00:00Z"
    assert data["icechunk:repository"] == "energy/cen/PT1H/repository"
    assert data["icechunk:entity_id"] == item["id"]
    assert data["icechunk:snapshot"] == repo.lookup_tag("v0.1.0")


def test_collection_describes_the_release(processed: tuple[Path, MagicMock]) -> None:
    """Happy path: the release's Collection summarizes its Items and states the terms.

    Args:
        processed (tuple[Path, MagicMock]): The output directory and the map builder.
    """
    path = Path(processed[0], "stac", "cen-pt1h__v0.1.0", "collection.json")
    coll = json.loads(path.read_text())

    assert coll["id"] == "cen-pt1h__v0.1.0"
    assert coll["title"] == "CEN (Chile) hourly generation per plant — release v0.1.0"
    assert coll["keywords"] == ["generation", "v0.1.0", "Chile", "CEN", "hourly"]
    # the system operator, country and continent the website's filters offer
    assert [theme["concepts"] for theme in coll["themes"][1:]] == [
        [{"id": "cen", "title": "Coordinador Eléctrico Nacional (CEN)"}],
        [{"id": "CL", "title": "Chile"}],
        [{"id": "south-america", "title": "South America"}],
    ]
    assert coll["summaries"]["energy:fuel_type"] == ["hybrid", "storage", "wind"]
    assert coll["links"][0]["href"] == processor.CEN_DATASET.license_url
    assert coll["description"].startswith("Hourly gross generation in MW")
    assert "academic, non-commercial" in coll["description"]
    assert coll["extent"]["temporal"]["interval"] == [
        ["2024-01-01T03:00:00Z", "2024-01-02T05:00:00Z"]
    ]


def test_rerun_reuses_the_releases_tag(
    processed: tuple[Path, MagicMock], make_processor: Callable
) -> None:
    """Happy path: processing the same release again reuses its tag, writing nothing new.

    Args:
        processed (tuple[Path, MagicMock]): The output directory and the map builder.
        make_processor (Callable): Factory for processors.
    """
    out_dir, _ = processed
    before = _items(out_dir)[_gid("1")]["assets"]["data"]["icechunk:snapshot"]

    with (
        patch.object(processing, "build_map"),
        patch.object(processing, "validate", _skip),
    ):
        make_processor(region_reg=_region_reg({})).process_data()

    assert _items(out_dir)[_gid("1")]["assets"]["data"]["icechunk:snapshot"] == before


def test_publishing_refuses_placeholder_urls(make_processor: Callable) -> None:
    """Failure path: publishing with the public config's placeholders stops at once.

    The same config works without publishing, which needs none of the URLs.

    Args:
        make_processor (Callable): Factory for processors.
    """
    placeholders = PUBLISH_CFG.model_copy(
        update={
            "url_public": "YOUR-PUBLIC-URL",
            "s3": PUBLISH_CFG.s3.model_copy(
                update={"url_stac_api": "YOUR-STAC-API-URL"}
            ),
        }
    )
    with pytest.raises(ValueError, match=r"url_public.*s3\.url_stac_api"):
        make_processor(publish_cfg=placeholders, publish=True)
    make_processor(publish_cfg=placeholders, publish=False)


def test_publishing_on_the_lsdf_route(make_processor: Callable, tmp_path: Path) -> None:
    """Happy path: the LSDF route publishes without any network access.

    The repository is written straight to the LSDF, and the STAC records, still naming
    the public data URL, are handed over through the inbox instead of the STAC API. The
    S3 route's placeholders don't matter.

    Args:
        make_processor (Callable): Factory for processors.
        tmp_path (Path): Pytest-provided temporary directory.
    """
    lsdf = Path(tmp_path, "lsdf")
    cfg = PUBLISH_CFG.model_copy(
        update={
            "route": "lsdf",
            "lsdf": PublishLsdf(
                dst_dir_data=Path(lsdf, "data"), dst_dir_inbox=Path(lsdf, "inbox")
            ),
            "s3": PublishS3(
                url_endpoint="YOUR-S3-ENDPOINT-URL", url_stac_api="YOUR-STAC-API-URL"
            ),
        }
    )
    _write_raw(Path(tmp_path, "raw", "cen", "1h"))
    with (
        patch.object(processing, "build_map"),
        patch.object(processing, "validate", _skip),
        patch.object(processing, "publish_stac") as mock_publish,
    ):
        make_processor(
            region_reg=_region_reg({}), publish_cfg=cfg, publish=True
        ).process_data()

    prefix = "energy/cen/PT1H/repository"
    repo = ic.Repository.open(
        ic.local_filesystem_storage(str(Path(lsdf, "data", "energybench", prefix)))
    )
    folder = Path(lsdf, "inbox", "cen-pt1h__v0.1.0")
    item = json.loads(next(Path(folder, "items").glob("*.json")).read_text())
    data = item["assets"]["data"]
    assert data["href"] == f"https://data.example.org/energybench/{prefix}"
    assert data["icechunk:snapshot"] == repo.lookup_tag("v0.1.0")
    assert Path(folder, "collection.json").is_file()
    mock_publish.assert_not_called()
    assert not Path(tmp_path, "processed", "cen", "icechunk").exists()


def test_repeated_rows_kept_for_review(processed: tuple[Path, MagicMock]) -> None:
    """Happy path: days without a clock change leave only CEN's repeats for review.

    Args:
        processed (tuple[Path, MagicMock]): The output directory and the map builder.
    """
    review = Path(processed[0], "review")
    assert [f.name for f in review.iterdir()] == ["repeated_rows_1h.csv"]
    repeats = pd.read_csv(Path(review, "repeated_rows_1h.csv"))
    assert repeats["operator"].tolist() == ["GEN SPA", "GEN SPA"]  # one per day


def test_ege_only_in_repeats_is_kept_for_review(
    make_processor: Callable, tmp_path: Path
) -> None:
    """Happy path: an EGE found only in rows the cleaning keeps out stays on record.

    TER DELTA only appears in a repeat of TER ALPHA's configuration, as cen-1978 in
    CEN's 2025-12-31 file. Its row goes to review, so the EGE isn't forgotten.

    Args:
        make_processor (Callable): Factory for processors.
        tmp_path (Path): Pytest-provided temporary directory.
    """
    raw_dir = Path(tmp_path, "raw", "cen", "1h")
    _write_raw(raw_dir)
    path = Path(raw_dir, "2024-01-01.csv")
    delta = _raw_row(  # TER ALPHA's configuration 10, again under another plant
        10,
        9.0,
        "TER DELTA",
        "2024-01-01 00:00:00",
        5.0,
        50.0,
        None,
        "Térmica",
        "Diésel",
    )
    pd.concat([pd.read_csv(path), pd.DataFrame([delta])]).to_csv(path, index=False)

    with (
        patch.object(processing, "build_map"),
        patch.object(processing, "validate", _skip),
    ):
        make_processor(region_reg=_region_reg({})).process_data()

    review = Path(tmp_path, "processed", "cen", "review")
    repeats = pd.read_csv(Path(review, "repeated_rows_1h.csv"))
    assert repeats.loc[repeats[NAME_COL] == "TER DELTA", "id"].tolist() == [_gid("9")]


def test_skipped_hour_placeholders_kept_for_review(
    make_processor: Callable, tmp_path: Path
) -> None:
    """Happy path: rows for hours the clocks skipped go to the review folder.

    Args:
        make_processor (Callable): Factory for processors.
        tmp_path (Path): Pytest-provided temporary directory.
    """
    prepare = CenProcessor._prepare_for_zarr

    def with_placeholder(
        self: CenProcessor, df: pd.DataFrame, day: str
    ) -> tuple[pd.DataFrame, dict[str, pd.DataFrame]]:
        out, _ = prepare(self, df, day)
        # one row per day, as if its hour had been skipped
        return out, {"skipped_hour_placeholders": df.head(1)}

    _write_raw(Path(tmp_path, "raw", "cen", "1h"))  # 2024-01-01 and 2024-01-02
    with (
        patch.object(CenProcessor, "_prepare_for_zarr", with_placeholder),
        patch.object(processing, "build_map"),
        patch.object(processing, "validate", _skip),
    ):
        make_processor(region_reg=_region_reg({})).process_data()

    review = Path(tmp_path, "processed", "cen", "review")
    assert sorted(f.name for f in review.iterdir()) == [
        "repeated_rows_1h.csv",
        "skipped_hour_placeholders_1h.csv",
    ]
    assert len(pd.read_csv(Path(review, "skipped_hour_placeholders_1h.csv"))) == 2


def test_file_error_names_the_file(make_processor: Callable, tmp_path: Path) -> None:
    """Failure path: an EGE's hour given twice stops processing and names the raw file.

    Args:
        make_processor (Callable): Factory for processors.
        tmp_path (Path): Pytest-provided temporary directory.
    """
    prepare = CenProcessor._prepare_for_zarr

    def twice(
        self: CenProcessor, df: pd.DataFrame, day: str
    ) -> tuple[pd.DataFrame, dict[str, pd.DataFrame]]:
        out, kept_out = prepare(self, df, day)
        return pd.concat([out, out.head(1)]), kept_out

    _write_raw(Path(tmp_path, "raw", "cen", "1h"))  # 2024-01-01 and 2024-01-02
    with (
        patch.object(CenProcessor, "_prepare_for_zarr", twice),
        patch.object(processing, "build_map"),
        pytest.raises(DataStructureError, match="given twice") as error,
    ):
        make_processor(region_reg=_region_reg({})).process_data()
    assert error.value.__notes__ == [
        f"Raw file: {Path(tmp_path, 'raw', 'cen', '1h', '2024-01-01.csv')}"
    ]


def test_process_data_without_raw(make_processor: Callable, tmp_path: Path) -> None:
    """Failure path: with no raw data, processing stops instead of publishing nothing.

    Args:
        make_processor (Callable): Factory for processors.
        tmp_path (Path): Pytest-provided temporary directory.
    """
    Path(tmp_path, "raw", "cen").mkdir(parents=True)
    with pytest.raises(MissingDataError, match="No raw 'cen' data"):
        make_processor().process_data()


def test_process_data_without_raw_for_the_periods(
    make_processor: Callable, tmp_path: Path
) -> None:
    """Failure path: with no raw data for the periods, processing stops and names them.

    Args:
        make_processor (Callable): Factory for processors.
        tmp_path (Path): Pytest-provided temporary directory.
    """
    _write_raw(Path(tmp_path, "raw", "cen", "1h"))  # 2024-01-01 and 2024-01-02
    with pytest.raises(MissingDataError, match=r"No raw 'cen' data .* for \['2023'\]"):
        make_processor(periods=["2023"]).process_data()


# ----------------------------------
# Tests: DST and vocabulary
# ----------------------------------
def _day(day: str, hours: list[tuple[str, int]]) -> pd.DataFrame:
    """One configuration's rows of a local day, as `_prepare_for_zarr` gets them.

    Args:
        day (str): The local date.
        hours (list[tuple[str, int]]): The rows' local time ('HH:MM') and 'hora'.

    Returns:
        pd.DataFrame: The rows, renamed to the shared layout, 1 MW each.
    """
    return pd.DataFrame(
        {
            "id": "cen_x",
            "id_opreal": 1,
            "timestamp": [f"{day} {t}:00" for t, _ in hours],
            "hora": [h for _, h in hours],
            "value": 1.0,
            "fuel_subtype": "Carbón",
        }
    )


def _clock(day: str, horas: list[int]) -> list[tuple[str, int]]:
    """CEN's labels for its hours of a day: 'hora' k is labeled (k-1) % 24 o'clock.

    Args:
        day (str): The local date.
        horas (list[int]): The rows' 'hora'.

    Returns:
        list[tuple[str, int]]: Each row's 'fecha_hora' time ('HH:MM') and 'hora'.
    """
    return [(f"{(h - 1) % 24:02d}:00", h) for h in horas]


@pytest.mark.parametrize(
    "day, hours", [("2023-04-01", 25), ("2023-09-03", 23), ("2023-06-01", 24)]
)
def test_local_day_in_utc(day: str, hours: int) -> None:
    """Happy path: a local day in Chile lasts 25, 23 or 24 hours around DST changes.

    Args:
        day (str): A local date in Chile.
        hours (int): Its expected length in hours.
    """
    start, end = get_period_bounds(day, CenProcessor.TZ)
    assert (end - start).total_seconds() / 3600 == hours


def test_fall_back_saturday_holds_the_first_repeated_hour(
    make_processor: Callable,
) -> None:
    """Happy path: Saturday's 23:00 before clocks are set back is DST (UTC-3).

    On 2023-04-01, Chile's clocks went from 24:00 (UTC-3) back to 23:00 (UTC-4).

    Args:
        make_processor (Callable): Factory for processors.
    """
    df = _day("2023-04-01", _clock("2023-04-01", list(range(1, 25))))
    out, _ = make_processor()._prepare_for_zarr(df, "2023-04-01")

    assert out["timestamp"].nunique() == 24
    assert out["timestamp"].max() == pd.Timestamp("2023-04-02 02:00", tz="UTC")


def test_fall_back_sunday_adds_the_repeated_hour_as_hora_25(
    make_processor: Callable,
) -> None:
    """Happy path: Sunday's 'hora' 25 (labeled 00:00) is the repeated 23:00, UTC-4.

    So Saturday's and Sunday's files together give every UTC hour exactly once.

    Args:
        make_processor (Callable): Factory for processors.
    """
    df = _day("2023-04-02", _clock("2023-04-02", list(range(1, 26))))
    out, review = make_processor()._prepare_for_zarr(df, "2023-04-02")
    placeholders = review["skipped_hour_placeholders"]

    assert out["timestamp"].nunique() == 25
    assert out["timestamp"].min() == pd.Timestamp("2023-04-02 03:00", tz="UTC")
    assert out["timestamp"].max() == pd.Timestamp("2023-04-03 03:00", tz="UTC")
    assert out["value"].sum() == 25.0 and placeholders.empty


def test_spring_forward_placeholder_is_kept_out_and_returned(
    make_processor: Callable,
) -> None:
    """Happy path: the placeholder for the skipped hour is returned for review.

    Sunday's 'hora' 1 is labeled 00:00, a time the clocks skipped, so it isn't an hour.
    The 23 real hours become UTC.

    Args:
        make_processor (Callable): Factory for processors.
    """
    df = _day("2023-09-03", _clock("2023-09-03", list(range(1, 25))))
    df.loc[df["hora"] == 1, "value"] = 0.0
    out, review = make_processor()._prepare_for_zarr(df, "2023-09-03")
    placeholders = review["skipped_hour_placeholders"]

    assert out["timestamp"].nunique() == 23
    assert out["timestamp"].min() == pd.Timestamp("2023-09-03 04:00", tz="UTC")
    assert placeholders["hora"].tolist() == [1]


@pytest.mark.parametrize(
    "day, rows",
    [
        ("2023-06-01", [("23:00", 24), ("00:00", 25)]),  # 'hora' 25 without a change
        ("2023-06-01", [("05:00", 6), ("05:00", 6)]),  # the same hour twice
        ("2023-06-01", [("05:00", 7)]),  # label disagrees with 'hora'
        ("2023-06-01", [("01:00", 26)]),  # no such 'hora'
    ],
    ids=["hora_25_no_change", "double_hour", "label_mismatch", "hora_26"],
)
def test_hours_that_cant_be_placed_raise(
    make_processor: Callable, day: str, rows: list[tuple[str, int]]
) -> None:
    """Failure path: an hour that can't be placed in UTC exactly once stops processing.

    Args:
        make_processor (Callable): Factory for processors.
        day (str): The local date.
        rows (list[tuple[str, int]]): The rows' local time and 'hora'.
    """
    df = _day(day, rows).assign(value=[1.0, 2.0][: len(rows)])
    with pytest.raises(DataStructureError):
        make_processor()._prepare_for_zarr(df, day)


# ----------------------------------
# Tests: repeated hours
# ----------------------------------
def test_repeated_hours_keep_the_first_rows(make_processor: Callable) -> None:
    """Happy path: a configuration's hour held again with the same value is dropped.

    As in CEN's 31 December files, the repeat carries the plant details of a later
    download, so dropping identical rows leaves it in. The first copy's rows stay.

    Args:
        make_processor (Callable): Factory for processors.
    """
    day = "2009-12-31"
    first = _day(day, _clock(day, [1, 2, 3])).assign(operator="GEN SA")
    again = _day(day, _clock(day, [2, 3])).assign(operator="GEN SPA")
    df = pd.concat([first, again], ignore_index=True)

    out, kept_out = make_processor()._clean_file(df, day)

    assert out["hora"].tolist() == [1, 2, 3]
    assert (out["operator"] == "GEN SA").all()
    assert kept_out["repeated_rows"]["operator"].tolist() == ["GEN SPA", "GEN SPA"]
    assert kept_out["disputed_hours"].empty


def test_fall_back_hour_25_is_not_a_repeat(make_processor: Callable) -> None:
    """Happy path: 'hora' 25 shares its 00:00 label with 'hora' 1, but is its own hour.

    Args:
        make_processor (Callable): Factory for processors.
    """
    day = "2023-04-02"
    df = _day(day, _clock(day, list(range(1, 26))))

    out, kept_out = make_processor()._clean_file(df, day)
    assert len(out) == 25
    assert kept_out == {}


def test_repeated_hour_in_doubt_leaves_the_eges_hour_out(
    make_processor: Callable,
) -> None:
    """Happy path: copies that disagree, even by rounding, leave the EGE's hour out.

    Neither copy is known to be right. The EGE's other configurations go too, so its
    total for the hour is missing rather than too low; other EGEs keep the hour.

    Args:
        make_processor (Callable): Factory for processors.
    """
    day = "2017-12-31"
    first = _day(day, _clock(day, [1, 2]))
    again = _day(day, _clock(day, [2])).assign(value=1.004)
    other_config = _day(day, _clock(day, [1, 2])).assign(id_opreal=2)
    other_ege = _day(day, _clock(day, [1, 2])).assign(id="cen_y", id_opreal=3)
    df = pd.concat([first, again, other_config, other_ege], ignore_index=True)

    out, kept_out = make_processor()._clean_file(df, day)

    assert sorted(zip(out["id"], out["id_opreal"], out["hora"])) == [
        ("cen_x", 1, 1),
        ("cen_x", 2, 1),
        ("cen_y", 3, 1),
        ("cen_y", 3, 2),
    ]
    # the hour's copies of both configurations, the disagreeing repeat included
    disputed = kept_out["disputed_hours"]
    assert sorted(zip(disputed["id_opreal"], disputed["hora"])) == [
        (1, 2),
        (1, 2),
        (2, 2),
    ]
    assert kept_out["repeated_rows"].empty


@pytest.mark.parametrize(
    "main, sub, fuel",
    [
        ("Térmica", "Carbón", ("coal", None)),
        ("Hidráulica", "Embalse", ("hydro", ["reservoir"])),
        ("Solar", None, ("solar", ["pv"])),
        ("Térmica", "Termosolar", ("solar", ["csp"])),
        ("Térmica", "Cogeneración", ("biomass", ["chp"])),  # ID 1907: its own fuel
    ],
)
def test_stac_fuels(cen: CenProcessor, main: str, sub: str | None, fuel: tuple) -> None:
    """Happy path: CEN's (type, subtype) maps to STAC's fuel as listed in FUELS_TO_STAC.

    Args:
        cen (CenProcessor): The processor.
        main (str): CEN's 'tipo_tecnologia'.
        sub (str | None): CEN's 'subtipo_tecnologia'.
        fuel (tuple): The expected (fuel_type, fuel_subtype).
    """
    df = pd.DataFrame({"id": ["cen-1907"], "fuel_type": [main], "fuel_subtype": [sub]})
    out = cen.fuel_def.map(df)
    assert tuple(out.loc["cen-1907", ["fuel_type", "fuel_subtype"]]) == fuel


def test_stac_fuels_ignore_case_and_accents(cen: CenProcessor) -> None:
    """Happy path: CEN's spellings of one technology map alike, one row per EGE.

    E.g. 'Cogeneracion' and 'Cogeneración' (CEN uses both), or 'TÉRMICA' and 'Térmica'.

    Args:
        cen (CenProcessor): The processor.
    """
    df = pd.DataFrame(
        {
            "id": ["cen-1907", "cen-1907", "cen-5"],
            "fuel_type": ["Térmica", "Termica", "TÉRMICA"],
            "fuel_subtype": ["Cogeneración", "Cogeneracion", "Carbón"],
        }
    )
    out = cen.fuel_def.map(df)
    assert out["fuel_type"].to_dict() == {"cen-1907": "biomass", "cen-5": "coal"}
    assert out.loc["cen-1907", "fuel_subtype"] == ["chp"]
    assert pd.isna(out.loc["cen-5", "fuel_subtype"])


def test_unmapped_vocabulary_raises(cen: CenProcessor) -> None:
    """Failure path: a type or status without a mapping stops processing, all listed.

    Args:
        cen (CenProcessor): The processor.
    """
    df = pd.DataFrame(
        {
            "id": ["cen-1", "cen-2"],
            "fuel_type": ["Mareomotriz", "Solar"],
            "fuel_subtype": None,
        }
    )
    with pytest.raises(DataStructureError, match="Mareomotriz"):
        cen.fuel_def.map(df)
    # a cogeneration plant without its own fuel defined names none
    cogen = pd.DataFrame(
        {"id": ["cen-999"], "fuel_type": "Térmica", "fuel_subtype": "Cogeneración"}
    )
    with pytest.raises(DataStructureError, match="cen-999"):
        cen.fuel_def.map(cogen)
    with pytest.raises(DataStructureError, match="En Limbo"):
        cen.status_def.map(pd.Series(["Operativa", "En Limbo", None]))
    with pytest.raises(DataStructureError, match="OCULTO"):
        cen.status_def.map(pd.Series(["OCULTO", "NO_MOSTRAR"]))


@pytest.mark.parametrize(
    "raw, status",
    [
        ("NO_MOSTRAR", "decommissioned"),  # square bracket terms in CEN's name
        ("No_Mostrar", "decommissioned"),  # spellings compared normalized
        ("EN_REVISION", "under_construction"),
        ("En Pruebas", "active"),  # the location data's estados
        ("Fuera de Servicio", "inactive"),
        (None, None),
    ],
)
def test_stac_status(cen: CenProcessor, raw: str | None, status: str | None) -> None:
    """Happy path: a name's square bracket term or the location data's estado maps to STAC's.

    Which of the two decides: s. `test_item_values`.

    Args:
        cen (CenProcessor): The processor.
        raw (str | None): A square bracket term or the location data's status.
        status (str | None): The expected STAC status.
    """
    out = cen.status_def.map(pd.Series([raw]))
    assert out.tolist() == [status] if status else out.isna().all()
