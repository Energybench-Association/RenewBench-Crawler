# tests/weather/regridding/test_processor.py
"""Tests for rbc.weather.regridding.processor: HealpixProcessor."""

import json
import shutil
from pathlib import Path

import icechunk as ic
import numpy as np
import pytest
import xarray as xr

from rbc.config.schema import (
    PublishConfig,
    PublishLsdf,
    PublishS3,
    RegridHealpixConfig,
    RegridPaths,
)
from rbc.publish.stac import WORLD_BBOX
from rbc.weather.regridding import processor as mod
from rbc.weather.regridding.base import GridRegridder

SOURCE = "barra2_r2"  # any source, its regridder is replaced by the stub
RELEASE = "v0.1.0"


class _StubRegridder(GridRegridder):
    """A regridder that fabricates a pyramid instead of reading raw data.

    Levels 0 and 1 of the real HEALPix grid, so the writer's cell coordinates are
    grid-doctor's own, 12 and 48 cells wide.

    Attributes:
        barren (tuple): Months whose raw data is "missing", so they yield no key.
        broken (tuple): Variables whose regrid raises.
    """

    barren: tuple = ()
    broken: tuple = ()

    def tasks(self) -> list[tuple]:
        """Return one task per month of the run.

        Returns:
            list[tuple]: (year, month) tasks.
        """
        return [(year, month) for year in self.years for month in self.months]

    def _discover_variables(self, task: tuple) -> list[str]:
        """Return the variables a month holds.

        Args:
            task (tuple): (year, month) task.

        Returns:
            list[str]: One variable, or none for a month listed in `barren`.
        """
        return [] if task[1] in self.barren else ["temperature"]

    def _grid_metadata_path(self) -> Path | None:
        """Return the source's grid file.

        Returns:
            Path | None: None, this stub needs no weights.
        """
        return None

    def _variable_mapping(self) -> dict[str, str]:
        """Return the source's variable names.

        Returns:
            dict[str, str]: Empty, this stub uses canonical names.
        """
        return {}

    def _load_source_chunk(self, task: tuple, variable: str) -> xr.Dataset:
        """Load raw data, which this stub never does.

        Args:
            task (tuple): (year, month) task.
            variable (str): Canonical variable name.

        Returns:
            xr.Dataset: Never.

        Raises:
            AssertionError: Always; `regrid_key` is overridden.
        """
        raise AssertionError("the stub regrids without reading raw data")

    def encoding_for(self, variable: str) -> dict | None:
        """Return the variable's encoding.

        Args:
            variable (str): Canonical variable name.

        Returns:
            dict | None: None, written as regridded.
        """
        return None

    def regrid_key(self, key: tuple) -> dict[int, xr.Dataset]:
        """Fabricate one key's pyramid over the month's own timestamps.

        Args:
            key (tuple): The (year, month, variable) key.

        Returns:
            dict[int, xr.Dataset]: One Dataset per level.

        Raises:
            RuntimeError: If the key's variable is listed in `broken`.
        """
        if key[-1] in self.broken:
            raise RuntimeError(f"regrid of {key} went wrong")
        times = self.expected_times(key[:2])
        return {
            level: xr.Dataset(
                {
                    key[-1]: (
                        ("time", "cell"),
                        np.full((times.size, 12 * 4**level), float(level)),
                    )
                },
                coords={"time": times, "cell": np.arange(12 * 4**level)},
                attrs={"healpix_level": level, "healpix_order": "nested"},
            )
            for level in range(self.min_level, self.max_level + 1)
        }


@pytest.fixture
def paths(tmp_path: Path) -> RegridPaths:
    """Provide the run's paths, all under a temporary directory.

    Args:
        tmp_path (Path): Pytest-provided temporary directory.

    Returns:
        RegridPaths: Raw, work and resources directories.
    """
    raw = Path(tmp_path, "raw")
    raw.mkdir()
    return RegridPaths(
        dst_dir_raw=raw,
        dst_dir_proc=Path(tmp_path, "proc"),
        resources_dir=Path(tmp_path, "resources"),
    )


@pytest.fixture
def cfg(paths: RegridPaths) -> RegridHealpixConfig:
    """Provide a regrid config over the two coarsest levels.

    Args:
        paths (RegridPaths): The run's paths.

    Returns:
        RegridHealpixConfig: Config with levels 0 to 1.
    """
    return RegridHealpixConfig(
        paths=paths,
        healpix_min_level=0,
        healpix_max_level={SOURCE: 1},
        block_memory_mb=8,
    )


@pytest.fixture
def publish_cfg(tmp_path: Path) -> PublishConfig:
    """Provide a publish config nothing is published through.

    Args:
        tmp_path (Path): Pytest-provided temporary directory.

    Returns:
        PublishConfig: The LSDF route, pointing into the temporary directory.
    """
    return PublishConfig(
        route="lsdf",
        url_public="https://data.example.org",
        lsdf=PublishLsdf(
            dst_dir_data=Path(tmp_path, "lsdf", "data"),
            dst_dir_inbox=Path(tmp_path, "lsdf", "inbox"),
        ),
        s3=PublishS3(url_endpoint="https://s3.example.org", url_stac_api="https://api"),
    )


@pytest.fixture
def stub(monkeypatch: pytest.MonkeyPatch) -> type[_StubRegridder]:
    """Serve the test's source with the stub regridder.

    Args:
        monkeypatch (pytest.MonkeyPatch): Pytest's patcher.

    Returns:
        type[_StubRegridder]: The stub class, to set `barren` or `broken` on.
    """
    monkeypatch.setitem(mod._REGRIDDERS, SOURCE, (_StubRegridder, {}))
    monkeypatch.setattr(_StubRegridder, "barren", (), raising=False)
    monkeypatch.setattr(_StubRegridder, "broken", (), raising=False)
    return _StubRegridder


def _processor(
    cfg: RegridHealpixConfig,
    publish_cfg: PublishConfig,
    months: list[str] | None = None,
    dry_run: bool = False,
) -> mod.HealpixProcessor:
    """Build a processor that writes locally.

    Args:
        cfg (RegridHealpixConfig): The run's config.
        publish_cfg (PublishConfig): Where releases would be published.
        months (list[str] | None, optional): Months to regrid. Defaults to January.
        dry_run (bool, optional): Resolve the selection without writing.

    Returns:
        mod.HealpixProcessor: The processor, publishing nothing.
    """
    return mod.HealpixProcessor(
        cfg=cfg,
        release=RELEASE,
        publish_cfg=publish_cfg,
        years=[2025],
        months=months or ["01"],
        sources=[SOURCE],
        publish=False,
        dry_run=dry_run,
    )


def _repository(cfg: RegridHealpixConfig) -> ic.Repository:
    """Open the repository a local run wrote.

    Args:
        cfg (RegridHealpixConfig): The run's config.

    Returns:
        ic.Repository: The source's repository.
    """
    return ic.Repository.open(
        ic.local_filesystem_storage(
            str(
                Path(
                    cfg.paths.dst_dir_proc,
                    "icechunk",
                    "weather",
                    SOURCE,
                    "PT1H",
                    "repository",
                )
            )
        )
    )


def _run(processor: mod.HealpixProcessor) -> None:
    """Run a processor, skipping the test if the STAC schemas are unreachable.

    Args:
        processor (mod.HealpixProcessor): The processor to run.
    """
    try:
        processor.process_data()
    except OSError as e:  # pystac fetches the schemas to validate against
        pytest.skip(f"STAC schemas unreachable: {e}")


class TestRelease:
    """Tests for a source going from raw data to a tagged, described release."""

    def test_a_release_is_tagged_and_described(
        self,
        cfg: RegridHealpixConfig,
        publish_cfg: PublishConfig,
        stub: type[_StubRegridder],
    ) -> None:
        """Happy path: the run tags the release and writes one Item per level.

        Args:
            cfg (RegridHealpixConfig): The run's config.
            publish_cfg (PublishConfig): Where releases would be published.
            stub (type[_StubRegridder]): The stub serving the source.
        """
        _run(_processor(cfg, publish_cfg))

        assert _repository(cfg).list_tags() == {RELEASE}

        folder = Path(cfg.paths.dst_dir_proc, "stac", f"{SOURCE}-pt1h__{RELEASE}")
        collection = json.loads(Path(folder, "collection.json").read_text())
        assert collection["summaries"]["healpix:level"] == {"minimum": 0, "maximum": 1}
        assert collection["extent"]["spatial"]["bbox"] == [WORLD_BBOX]
        assert sorted(p.stem for p in Path(folder, "items").iterdir()) == [
            f"{SOURCE}-pt1h-level_0",
            f"{SOURCE}-pt1h-level_1",
        ]

        item = json.loads(
            Path(folder, "items", f"{SOURCE}-pt1h-level_1.json").read_text()
        )
        assert item["properties"]["healpix:n_cells"] == 48
        assert list(item["properties"]["cube:variables"]) == ["temperature"]
        assert item["assets"]["data"]["icechunk:group"] == "level_1"
        # not published, so the asset names the local repository
        assert item["assets"]["data"]["href"].endswith("repository")

    def test_a_tagged_release_is_described_again_but_not_rewritten(
        self,
        cfg: RegridHealpixConfig,
        publish_cfg: PublishConfig,
        stub: type[_StubRegridder],
    ) -> None:
        """Happy path: a second run leaves the data alone and rebuilds the records.

        Writing the records is the step most likely to fail on its own, so a rerun has
        to repair it rather than find the tag and stop.

        Args:
            cfg (RegridHealpixConfig): The run's config.
            publish_cfg (PublishConfig): Where releases would be published.
            stub (type[_StubRegridder]): The stub serving the source.
        """
        _run(_processor(cfg, publish_cfg))
        before = _repository(cfg).lookup_tag(RELEASE)
        folder = Path(cfg.paths.dst_dir_proc, "stac", f"{SOURCE}-pt1h__{RELEASE}")
        shutil.rmtree(folder)  # as a failed publish leaves it

        _run(_processor(cfg, publish_cfg))

        assert _repository(cfg).lookup_tag(RELEASE) == before
        assert Path(folder, "collection.json").exists()

    def test_a_month_is_one_commit(
        self,
        cfg: RegridHealpixConfig,
        publish_cfg: PublishConfig,
        stub: type[_StubRegridder],
    ) -> None:
        """Happy path: each month is committed on its own, after one reservation.

        Args:
            cfg (RegridHealpixConfig): The run's config.
            publish_cfg (PublishConfig): Where releases would be published.
            stub (type[_StubRegridder]): The stub serving the source.
        """
        _run(_processor(cfg, publish_cfg, months=["01", "02"]))

        messages = [
            snapshot.message
            for snapshot in _repository(cfg).ancestry(branch="main")
            if snapshot.message
        ]
        assert [m for m in messages if "2025-01" in m]
        assert [m for m in messages if "2025-02" in m]
        assert len([m for m in messages if "reserve" in m]) == 1


class TestCompleteness:
    """Tests for the gate between writing a source and releasing it."""

    def test_a_failed_task_blocks_the_release(
        self,
        cfg: RegridHealpixConfig,
        publish_cfg: PublishConfig,
        stub: type[_StubRegridder],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Failure path: a task that raised leaves the release untagged.

        Args:
            cfg (RegridHealpixConfig): The run's config.
            publish_cfg (PublishConfig): Where releases would be published.
            stub (type[_StubRegridder]): The stub serving the source.
            monkeypatch (pytest.MonkeyPatch): Pytest's patcher.
        """
        monkeypatch.setattr(stub, "broken", ("temperature",))

        with pytest.raises(RuntimeError, match="were not released"):
            _processor(cfg, publish_cfg).process_data()

        assert _repository(cfg).list_tags() == set()

    def test_a_month_without_raw_data_blocks_the_release(
        self,
        cfg: RegridHealpixConfig,
        publish_cfg: PublishConfig,
        stub: type[_StubRegridder],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Failure path: a month whose files are missing yields no key, and is caught.

        Args:
            cfg (RegridHealpixConfig): The run's config.
            publish_cfg (PublishConfig): Where releases would be published.
            stub (type[_StubRegridder]): The stub serving the source.
            monkeypatch (pytest.MonkeyPatch): Pytest's patcher.
        """
        monkeypatch.setattr(stub, "barren", ("02",))

        with pytest.raises(RuntimeError, match="no raw data at all"):
            _processor(cfg, publish_cfg, months=["01", "02"]).process_data()

        assert _repository(cfg).list_tags() == set()


class TestDryRun:
    """Tests for the pass that resolves a selection without writing it."""

    def test_writes_nothing(
        self,
        cfg: RegridHealpixConfig,
        publish_cfg: PublishConfig,
        stub: type[_StubRegridder],
    ) -> None:
        """Happy path: a dry run resolves the keys and leaves no repository behind.

        Args:
            cfg (RegridHealpixConfig): The run's config.
            publish_cfg (PublishConfig): Where releases would be published.
            stub (type[_StubRegridder]): The stub serving the source.
        """
        _processor(cfg, publish_cfg, months=["01", "02"], dry_run=True).process_data()

        assert not Path(cfg.paths.dst_dir_proc, "icechunk").exists()
        assert not Path(cfg.paths.dst_dir_proc, "stac").exists()

    def test_walks_every_pending_key(
        self,
        cfg: RegridHealpixConfig,
        publish_cfg: PublishConfig,
        stub: type[_StubRegridder],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Failure path: a key that cannot be resolved surfaces in the dry run.

        What the pass is for: the weights a key needs are resolved, and computed
        where there are none, so a dry run is where that first fails.

        Args:
            cfg (RegridHealpixConfig): The run's config.
            publish_cfg (PublishConfig): Where releases would be published.
            stub (type[_StubRegridder]): The stub serving the source.
            monkeypatch (pytest.MonkeyPatch): Pytest's patcher.
        """
        monkeypatch.setattr(stub, "broken", ("temperature",))

        with pytest.raises(RuntimeError, match="regrid of"):
            _processor(cfg, publish_cfg, dry_run=True).process_data()

    def test_reports_a_month_without_raw_data(
        self,
        cfg: RegridHealpixConfig,
        publish_cfg: PublishConfig,
        stub: type[_StubRegridder],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Failure path: the month that would block the release is named here.

        The completeness gate runs after a whole run has been written, which a dry
        run never reaches, so the dry run has to say so itself.

        Args:
            cfg (RegridHealpixConfig): The run's config.
            publish_cfg (PublishConfig): Where releases would be published.
            stub (type[_StubRegridder]): The stub serving the source.
            monkeypatch (pytest.MonkeyPatch): Pytest's patcher.
        """
        monkeypatch.setattr(stub, "barren", ("02",))

        with pytest.raises(RuntimeError, match="no raw data at all") as raised:
            _processor(
                cfg, publish_cfg, months=["01", "02"], dry_run=True
            ).process_data()

        assert "dry run" in str(raised.value)
        assert not Path(cfg.paths.dst_dir_proc, "icechunk").exists()


class TestSelection:
    """Tests for what the processor accepts as a run."""

    def test_an_unknown_source_raises(
        self, cfg: RegridHealpixConfig, publish_cfg: PublishConfig
    ) -> None:
        """Failure path: a source nothing can regrid is refused up front.

        Args:
            cfg (RegridHealpixConfig): The run's config.
            publish_cfg (PublishConfig): Where releases would be published.
        """
        with pytest.raises(ValueError, match="Unknown source"):
            mod.HealpixProcessor(
                cfg=cfg,
                release=RELEASE,
                publish_cfg=publish_cfg,
                years=[2025],
                sources=["era6"],
                publish=False,
            )

    def test_a_source_without_a_max_level_raises(
        self, cfg: RegridHealpixConfig, publish_cfg: PublishConfig
    ) -> None:
        """Failure path: a source the config says nothing about is refused up front.

        Args:
            cfg (RegridHealpixConfig): The run's config, holding only one source.
            publish_cfg (PublishConfig): Where releases would be published.
        """
        with pytest.raises(ValueError, match="healpix_max_level"):
            mod.HealpixProcessor(
                cfg=cfg,
                release=RELEASE,
                publish_cfg=publish_cfg,
                years=[2025],
                sources=["era5_global"],
                publish=False,
            )


class TestWorkSplitting:
    """Tests for how a run's keys are grouped and handed out."""

    def test_keys_are_grouped_by_month_chronologically(self) -> None:
        """Happy path: one group per month, earliest first."""
        keys = [(2025, "02", "a"), (2025, "01", "b"), (2025, "01", "a")]

        assert mod._by_month(keys) == [
            ((2025, "01"), [(2025, "01", "b"), (2025, "01", "a")]),
            ((2025, "02"), [(2025, "02", "a")]),
        ]

    def test_a_variables_first_key_stays_with_the_coordinator(self) -> None:
        """Happy path: the key that creates a variable's array is never forked."""
        seen = {"known"}
        keys = [(2025, "01", "known"), (2025, "01", "new"), (2025, "02", "new")]

        serial, parallel = mod.HealpixProcessor._split_by_novelty(keys, seen)

        assert serial == [(2025, "01", "new")]
        assert parallel == [(2025, "01", "known"), (2025, "02", "new")]
        assert seen == {"known", "new"}
