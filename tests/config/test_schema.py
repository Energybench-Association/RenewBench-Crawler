# tests/config/test_schema.py
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from rbc.config import schema as schema_module
from rbc.config.schema import (
    SCHEMA_REGISTRY,
    AccessAPI,
    AccessValidation,
    Paths,
    PathValidation,
)


# -------------------------------------------------
# Tests - Validator schemas
# -------------------------------------------------
class TestPathValidation:
    """Tests for the "PathValidation" validator class."""

    def test_check_paths(self) -> None:
        """Happy path for "PathValidation" class."""
        with patch("rbc.config.schema.Path.mkdir") as mock_mkdir:
            obj = Paths(dst_dir_raw="/tmp/str")
            config = PathValidation.check_paths(obj)

            assert config.dst_dir_raw == Path("/tmp/str")
            assert mock_mkdir.call_count == 1

    @pytest.mark.filterwarnings("ignore:Pydantic serializer warnings")
    def test_check_paths_ignores_non_string(self) -> None:
        """Happy path for "PathValidation" class, where non-str/path values are ignored."""
        with patch("rbc.config.schema.Path.mkdir") as mock_mkdir:
            obj = Paths.model_construct(dst_dir_raw=42)
            PathValidation.check_paths(obj)

            assert mock_mkdir.call_count == 0  # skips int, does not run mkdir

    def test_check_paths_permission_error(self) -> None:
        """Failure path for "PathValidation" class, where permission/OS issues cause error."""
        with patch("rbc.config.schema.Path.mkdir") as mock_mkdir:
            mock_mkdir.side_effect = PermissionError("Permission denied")
            obj = Paths(dst_dir_raw="/root/secret")

            with pytest.raises(ValueError, match="not writable or cannot be created"):
                PathValidation.check_paths(obj)


class TestAccessValidation:
    """Tests for the "AccessValidation" validator class."""

    @pytest.mark.parametrize("access_input", ["real_api_key", 42])
    @pytest.mark.filterwarnings("ignore:Pydantic serializer warnings")
    def test_check_access_values(self, access_input: Any) -> None:
        """Happy path for "AccessValidation" class, with valid string or different type.

        Args:
            access_input (Any): Access input value to be validated.
        """
        obj = AccessAPI.model_construct(api_key=access_input)
        config = AccessValidation.check_access_values(obj)

        assert config is not None
        assert config.api_key == access_input

    def test_check_access_handles_none(self) -> None:
        """Happy path for "AccessValidation" class, if access is None."""
        assert AccessValidation.check_access_values(None) is None

    @pytest.mark.parametrize(
        "invalid_value, expected_error_msg",
        [
            ("   ", "is empty"),
            ("", "is empty"),
            ("YOUR-SECRET", "still contains the placeholder"),
            ("DO-NOT-COMMIT", "still contains the placeholder"),
        ],
        ids=["whitespace", "empty", "placeholder_secret", "placeholder_commit"],
    )
    def test_check_access_values_value_error(
        self, invalid_value: str, expected_error_msg: str
    ) -> None:
        """Failure path for "AccessValidation" when ValueError is raised."""
        obj = AccessAPI(api_key=invalid_value)

        with pytest.raises(ValueError, match=expected_error_msg):
            AccessValidation.check_access_values(obj)


# -------------------------------------------------
# Tests - Schema usage
# -------------------------------------------------
@pytest.mark.parametrize("source", list(SCHEMA_REGISTRY.keys()))
def test_config_validates(source: str, source_configs: dict) -> None:
    """Happy path for data source schemas.

    Check the config output is valid given a set of expected inputs.

    Args:
        source (str): Name of the data source.
        source_configs (dict): Dictionary of all source configurations.
    """
    schema = SCHEMA_REGISTRY[source]
    cfg_dict = source_configs[source]

    received_cfg_obj = schema.model_validate({"source": source, **cfg_dict})
    received_cfg_dict = received_cfg_obj.model_dump(mode="json")

    assert received_cfg_obj.source == source
    for k, exp_v in cfg_dict.items():
        if isinstance(exp_v, dict):
            for sub_k, sub_v in exp_v.items():
                received_v = received_cfg_dict[k][sub_k]
                if isinstance(sub_v, str) and ("/" in sub_v or "\\" in sub_v):
                    assert Path(received_v) == Path(sub_v)
                else:
                    assert received_v == sub_v
        else:
            assert received_cfg_dict[k] == exp_v


@pytest.mark.parametrize("source", list(SCHEMA_REGISTRY.keys()))
@pytest.mark.parametrize("bad", ["", "   ", "YOUR-SECRET", "COMMIT"])
def test_config_with_access_rejects_placeholders(
    source: str, source_configs: dict, bad: str
) -> None:
    """Failure path for data source schemas with "access" fields.

    Check that schemas with access requirements reject placeholders or empty
    values.

    Args:
        source (str): Name of the data source.
        source_configs (dict): Dictionary of all source configurations.
        bad (str): Possible bad access string (placeholder or empty).
    """
    schema = SCHEMA_REGISTRY[source]
    cfg_dict = source_configs[source]

    if not cfg_dict.get("access"):
        pytest.skip(f"Source '{source}' has no access block. Skipped.")

    bad_cfg_dict = {
        "source": source,
        **cfg_dict,
        "access": {k: bad for k in cfg_dict["access"].keys()},
    }

    with pytest.raises(ValidationError):
        schema.model_validate(bad_cfg_dict)


@pytest.mark.parametrize(
    "override, expected",
    [
        ({}, ("zlib", 1, True)),
        ({"compression_level": 0}, None),
        ({"compressor": "lz4"}, None),
    ],
    ids=["defaults", "level_zero", "unknown_compressor"],
)
def test_regrid_healpix_compression(
    source_configs: dict, override: dict, expected: tuple | None
) -> None:
    """Compression fields fall back to zlib level 1 with shuffle, or are rejected.

    Args:
        source_configs (dict): Dictionary of all source configurations.
        override (dict): Compression fields to merge in; empty for defaults.
        expected (tuple | None): Expected (compressor, level, shuffle), or
            None if the override is invalid.
    """
    schema = SCHEMA_REGISTRY["regrid_healpix"]
    cfg_dict = {**source_configs["regrid_healpix"], **override}

    if expected is None:
        with pytest.raises(ValidationError):
            schema.model_validate(cfg_dict)
        return

    cfg = schema.model_validate(cfg_dict)
    assert (cfg.compressor, cfg.compression_level, cfg.shuffle) == expected


def test_configured_proc_dir_is_kept(tmp_path: Path) -> None:
    """Happy path: a configured dst_dir_proc is used as is, nothing is derived.

    Args:
        tmp_path (Path): Pytest-provided temporary directory.
    """
    paths = Paths(
        dst_dir_raw=Path(tmp_path, "raw", "ons"), dst_dir_proc=Path(tmp_path, "mine")
    )
    assert paths.dst_dir_proc == Path(tmp_path, "mine")


@pytest.mark.parametrize(
    "raw, expected",
    [
        (("data", "raw", "ons"), ("data", "processed", "ons")),  # "raw" folder swapped
        (("outputs2", "ons"), ("outputs2", "processed", "ons")),  # else beside raw dir
    ],
)
def test_proc_dir_defaults_beside_raw_dir(
    tmp_path: Path, raw: tuple[str, ...], expected: tuple[str, ...]
) -> None:
    """Happy path: without a configured dst_dir_proc, it's derived from dst_dir_raw.

    Without a "raw" folder to swap, it goes beside dst_dir_raw: the downloader created
    dst_dir_raw there, so its parent is writable. Two levels up wasn't (e.g. a cluster's
    shared workspace root), and as every config creates its paths on loading, that broke
    even the download scripts.

    Args:
        tmp_path (Path): Pytest-provided temporary directory.
        raw (tuple[str, ...]): Path parts of dst_dir_raw below `tmp_path`.
        expected (tuple[str, ...]): Path parts of the derived dst_dir_proc.
    """
    assert Paths(dst_dir_raw=Path(tmp_path, *raw)).dst_dir_proc == Path(
        tmp_path, *expected
    )


def test_config_leaves_proc_dir_to_processing(
    source_configs: dict, tmp_path: Path
) -> None:
    """Happy path: loading a config creates dst_dir_raw, but not dst_dir_proc.

    Every script loads a config, downloads too, while only processing writes into
    dst_dir_proc (and creates it then). Creating it on loading left empty folders behind
    for every operator that was only downloaded.

    Args:
        source_configs (dict): Dictionary of all source configurations.
        tmp_path (Path): Pytest-provided temporary directory (holds dst_dir_raw).
    """
    cfg = SCHEMA_REGISTRY["ons"].model_validate(
        {"source": "ons", **source_configs["ons"]}
    )

    assert Path(tmp_path, "ons").is_dir()
    assert cfg.paths.dst_dir_proc == Path(tmp_path, "processed", "ons")
    assert not cfg.paths.dst_dir_proc.exists()


def test_publish_config_checks_the_route_urls(
    source_configs: dict, tmp_path: Path
) -> None:
    """Happy & failure path: only the chosen route's placeholders block publishing.

    Args:
        source_configs (dict): Dictionary of all source configurations.
        tmp_path (Path): Stands in for the LSDF mount, which is not here.
    """
    schema = SCHEMA_REGISTRY["publish"]
    mounted = {
        **source_configs["publish"],
        "lsdf": {"dst_dir_data": str(tmp_path), "dst_dir_inbox": str(tmp_path)},
    }
    schema.model_validate(mounted).check_publishable()

    placeholders = {
        **source_configs["publish"],
        "url_public": "YOUR-PUBLIC-URL",
        "s3": {
            "url_endpoint": "YOUR-S3-ENDPOINT-URL",
            "url_stac_api": "YOUR-STAC-API-URL",
        },
    }
    with pytest.raises(
        ValueError, match=r"'url_public', 's3\.url_endpoint', 's3\.url_stac_api'"
    ):
        schema.model_validate(placeholders).check_publishable()

    # the LSDF route needs none of the S3 route's URLs
    with pytest.raises(ValueError, match=r"\['url_public'\]"):
        schema.model_validate({**placeholders, "route": "lsdf"}).check_publishable()


def test_publish_config_checks_the_lsdf_mount(
    source_configs: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Happy & failure path: the LSDF route refuses a mount it cannot write to.

    Catches the unmounted LSDF before a run reads anything, instead of at the
    `mkdir` inside the writer. The directories themselves need not exist yet; the
    writer makes them, so a writable parent is enough.

    Args:
        source_configs (dict): Dictionary of all source configurations.
        tmp_path (Path): Stands in for the mount.
        monkeypatch (pytest.MonkeyPatch): Closes the mount, which chmod cannot do
            for a test that may run as root.
    """
    schema = SCHEMA_REGISTRY["publish"]
    config = {
        **source_configs["publish"],
        "route": "lsdf",
        "lsdf": {
            "dst_dir_data": str(Path(tmp_path, "data")),
            "dst_dir_inbox": str(Path(tmp_path, "inbox")),
        },
    }
    schema.model_validate(config).check_publishable()

    monkeypatch.setattr(schema_module.os, "access", lambda *_: False)
    with pytest.raises(ValueError, match=r"lsdf\.dst_dir_data.*lsdf\.dst_dir_inbox"):
        schema.model_validate(config).check_publishable()


def test_publish_config_rejects_unknown_route(source_configs: dict) -> None:
    """Failure path: a route other than "lsdf" or "s3" is refused on loading.

    Args:
        source_configs (dict): Dictionary of all source configurations.
    """
    with pytest.raises(ValidationError, match="route"):
        SCHEMA_REGISTRY["publish"].model_validate(
            {**source_configs["publish"], "route": "ftp"}
        )
