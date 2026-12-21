# tests/config/test_loader.py
import argparse
import re
from pathlib import Path
from unittest.mock import patch

import pytest

import rbc.config.loader as loader
from rbc.config.schema import SCHEMA_REGISTRY, RegridHealpixConfig


# ----------------------------------
# Tests
# ----------------------------------
class TestLoadConfig:
    """Tests for the "load_config" function."""

    @pytest.mark.parametrize("source", list(SCHEMA_REGISTRY.keys()))
    def test_load_config(self, tmp_configs_dir: Path, source: str) -> None:
        """Happy path for "load_config" function.

        Check that "load_config" loads a YAML config for a source correctly.

        Args:
            tmp_configs_dir (Path): Path to the temporary config directory.
            source (str): Name of the data source (input to "load_config").
        """
        received_cfg_obj = loader.load_config(
            source=source, configs_dir=tmp_configs_dir
        )
        assert received_cfg_obj.source == source

    @pytest.mark.parametrize("source", list(SCHEMA_REGISTRY.keys()))
    def test_load_config_with_overrides(
        self, tmp_configs_dir: Path, source_configs: dict, source: str
    ) -> None:
        """Happy path for "load_config" function.

        Check that "load_config" loads a YAML config for a source correctly
        with overrides.

        Args:
            tmp_configs_dir (Path): Path to the temporary config directory.
            source_configs (dict): Dictionary of source configurations.
            source (str): Name of the data source (input to "load_config").
        """
        assert source in source_configs, f"Missing test cfg for source '{source}'"
        cfg_dict = source_configs[source]

        # "1" is accepted by each field type in the schemas (str, Path, int),
        # and matches no value in the fixture.
        overrides = {
            k: ({sub_k: "1" for sub_k in v} if isinstance(v, dict) else "1")
            for k, v in cfg_dict.items()
            if k != "route"  # a Literal takes no free text (s. test_schema.py)
        }

        with patch("rbc.config.schema.Path.mkdir"):
            received_cfg_obj = loader.load_config(
                source=source, configs_dir=tmp_configs_dir, overrides=overrides
            )

        received_cfg_dict = received_cfg_obj.model_dump(mode="json")

        for k, expected_v in overrides.items():
            if isinstance(expected_v, dict):
                for sub_k, sub_v in expected_v.items():
                    assert str(received_cfg_dict[k][sub_k]) == sub_v
            else:
                assert str(received_cfg_dict[k]) == expected_v

    def test_load_config_missing_file(self, tmp_configs_dir: Path) -> None:
        """Failure path for "load_config" function when YAML is missing.

        Args:
            tmp_configs_dir (Path): Path to the temporary config directory.
        """
        fake_cfg_path = Path(tmp_configs_dir, "fake.yaml")
        fake_cfg_path.unlink(missing_ok=True)

        with pytest.raises(ValueError, match="Source 'fake' is missing"):
            loader.load_config(source="fake", configs_dir=fake_cfg_path)

    def test_load_config_unknown_source(self, tmp_configs_dir: Path) -> None:
        """Failure path for "load_config" function when data source is not in registry.

        Args:
            tmp_configs_dir (Path): Path to the temporary config directory.
        """
        unknown_cfg_path = Path(tmp_configs_dir, "unknown.yaml")
        unknown_cfg_path.write_text("")

        with pytest.raises(ValueError, match="Unknown source"):
            loader.load_config(source="unknown", configs_dir=tmp_configs_dir)


# ----------------------------------
# Tests - Helper functions
# ----------------------------------
class TestUpdateConfig:
    """Tests for the "update_config" helper function."""

    @pytest.mark.parametrize(
        "input_cfg, updates, expected_cfg",
        [
            ({"a": 1}, {"a": 2}, {"a": 2}),
            ({"a": 1}, {"a": "none"}, {"a": None}),
            ({"a": {"b": 1}}, {"a": {"b": 2}}, {"a": {"b": 2}}),
        ],
        ids=["standard_update", "adapt_none", "nested_update"],
    )
    def test_update_config(
        self, input_cfg: dict, updates: dict, expected_cfg: dict
    ) -> None:
        """Happy path for "update_config" function.

        Args:
            input_cfg (dict): Dictionary of exemplary input config.
            updates (dict): Dictionary of updates.
            expected_cfg (dict): Dictionary of expected updated config.
        """
        assert expected_cfg == loader.update_config(input_cfg, updates)


class TestCheckOverrides:
    """Tests for the "check_overrides" and "schema_keys" helper functions."""

    def test_schema_keys(self) -> None:
        """Happy path for "schema_keys": nested schemas and mapping fields.

        A nested schema contributes its own fields as dotted paths, while a field
        holding a mapping contributes one wildcard path.
        """
        assert loader.schema_keys(RegridHealpixConfig) == {
            "source",
            "paths.dst_dir_raw",
            "paths.dst_dir_proc",
            "paths.resources_dir",
            "healpix_min_level",
            "healpix_max_level.*",
            "compressor",
            "compression_level",
            "shuffle",
            "block_memory_mb",
        }

    def test_check_overrides(self) -> None:
        """Happy path for "check_overrides" over the schemas of one run.

        A regrid run passes one set of overrides to its own schema and to the publish
        schema, so a key of either is accepted, as is any sub-key of a mapping field.
        """
        overrides = loader.parse_key_value_pairs(
            [
                "paths.dst_dir_raw=/a",
                "block_memory_mb=2048",
                "healpix_max_level.era5_global=7",
                "route=lsdf",
                "lsdf.dst_dir_inbox=/b",
            ]
        )
        loader.check_overrides(overrides, "regrid_healpix", "publish")

    @pytest.mark.parametrize(
        "pair, unknown",
        [
            ("block_memory_mbb=2048", "block_memory_mbb"),
            ("paths.dst_dir_prc=/a", "paths.dst_dir_prc"),
            ("pathz.dst_dir_proc=/a", "pathz.dst_dir_proc"),
            (" paths.dst_dir_raw=/a", " paths.dst_dir_raw"),
            ("healpix_max_level=7", "healpix_max_level"),
        ],
        ids=[
            "misspelled_field",
            "misspelled_nested_field",
            "misspelled_parent",
            "unsplit_option_block",
            "mapping_without_sub_key",
        ],
    )
    def test_check_overrides_unknown_key(self, pair: str, unknown: str) -> None:
        """Failure path for "check_overrides" when a key is in no schema.

        The unsplit option block is what a shell leaves behind when "$OPTS" is passed
        unquoted to a shell that does not word-split it: the rest of the block becomes
        the value and the key keeps a leading blank.

        Args:
            pair (str): The key-value pair to check.
            unknown (str): The key expected in the error message.
        """
        overrides = loader.parse_key_value_pairs([pair])
        with pytest.raises(ValueError, match="Unknown config override key"):
            loader.check_overrides(overrides, "regrid_healpix", "publish")

        with pytest.raises(ValueError, match=re.escape(repr(unknown))):
            loader.check_overrides(overrides, "regrid_healpix", "publish")

    def test_check_overrides_unknown_source(self) -> None:
        """Failure path for "check_overrides" when a source has no schema."""
        with pytest.raises(ValueError, match="Unknown source: fake"):
            loader.check_overrides({"a": "1"}, "fake")

    def test_load_config_unknown_override(self, tmp_configs_dir: Path) -> None:
        """Failure path for "load_config" when an override key is misspelled.

        The check runs before validation, so the misspelled key is named rather than
        the field whose default it silently left in place.

        Args:
            tmp_configs_dir (Path): Path to the temporary config directory.
        """
        with pytest.raises(ValueError, match="block_memory_mbb"):
            loader.load_config(
                source="regrid_healpix",
                configs_dir=tmp_configs_dir,
                overrides={"block_memory_mbb": "2048"},
            )


class TestParseKeyValuePairs:
    """Tests for the "parse_key_value_pairs" helper function."""

    @pytest.mark.parametrize(
        "inputs, expected_outputs",
        [
            ([], {}),
            (["a=1"], {"a": "1"}),
            (["a.b=x"], {"a": {"b": "x"}}),
            (["a.b=x", "c.d=y"], {"a": {"b": "x"}, "c": {"d": "y"}}),
            (["a.b.c=deep"], {"a": {"b": {"c": "deep"}}}),
        ],
        ids=[
            "none",
            "a_pair",
            "a_nested_pair",
            "two_nested_pairs",
            "a_deep_nested_pair",
        ],
    )
    def test_parse_key_value_pairs(self, inputs: list, expected_outputs: dict) -> None:
        """Happy path for "parse_key_value_pairs" function.

        Args:
            inputs (list): List of pairs to parse.
            expected_outputs (dict): Dictionary of expected outputs pairs.
        """
        returned_outputs = loader.parse_key_value_pairs(inputs)
        assert isinstance(returned_outputs, dict)
        assert expected_outputs == returned_outputs

    @pytest.mark.parametrize(
        "invalid_input, msg",
        [
            (["no_equals_sign"], "Invalid format"),
            (["a=1", "a.b=2"], "Conflict at 'a': cannot overwrite key"),
            (["a.b=2", "a=1"], "Conflict at 'a': cannot overwrite a"),
        ],
        ids=["no_equal", "variable_int_to_dict", "variable_dict_to_int"],
    )
    def test_parse_key_value_pairs_invalid_input(
        self, invalid_input: list, msg: str
    ) -> None:
        """Failure path for "parse_key_value_pairs" function when the input is invalid.

        Inputs are invalid if either the format isn't correct (no "=") or there is a
        conflict because key combinations were provided that can't overwrite one another.

        Args:
            invalid_input (list): List of invalid pairs to parse.
            msg (str): Message describing the error.
        """
        with pytest.raises(argparse.ArgumentTypeError, match=msg):
            loader.parse_key_value_pairs(invalid_input)


class TestParseRelease:
    """Tests for the "parse_release" helper function."""

    @pytest.mark.parametrize("release", ["v0.1.0", "v1.12.3"])
    def test_parse_release(self, release: str) -> None:
        """Happy path: a release of the format v<major>.<minor>.<patch> is kept as is.

        Args:
            release (str): A valid release.
        """
        assert loader.parse_release(release) == release

    @pytest.mark.parametrize("release", ["0.1.0", "v0.1", "v0.1.0-rc1", "V0.1.0", ""])
    def test_parse_release_invalid_input(self, release: str) -> None:
        """Failure path: a release of any other format is refused.

        Args:
            release (str): An invalid release.
        """
        with pytest.raises(argparse.ArgumentTypeError, match="Invalid release"):
            loader.parse_release(release)


class TestParsePeriod:
    """Tests for the "parse_period" helper function."""

    @pytest.mark.parametrize("period", ["2024", "2025-03", "2025-03-01"])
    def test_parse_period(self, period: str) -> None:
        """Happy path: a year, month or day is kept as is.

        Args:
            period (str): A valid period.
        """
        assert loader.parse_period(period) == period

    @pytest.mark.parametrize("period", ["24", "2025-3", "2025-13", "2025/03", "", "x"])
    def test_parse_period_invalid_input(self, period: str) -> None:
        """Failure path: a period of any other format is refused.

        Args:
            period (str): An invalid period.
        """
        with pytest.raises(argparse.ArgumentTypeError, match="Invalid period"):
            loader.parse_period(period)
