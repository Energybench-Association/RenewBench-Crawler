"""DATA SOURCE CONFIGURATION.

Loader for user-defined parameters (YAML config and CLI arguments)
"""

import argparse
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, get_args, get_origin

import yaml
from loguru import logger
from pydantic import BaseModel

from rbc.config.schema import SCHEMA_REGISTRY
from rbc.utils.temporal import DATE_PATTERN

ROOT_DIR: Path = Path(__file__).resolve().parents[2]
CONFIGS_DIR: Path = Path(ROOT_DIR, "configs")
# A release's version, e.g. "v0.1.0"
RELEASE_PATTERN = re.compile(r"v\d+\.\d+\.\d+")


def load_config(
    source: str,
    configs_dir: Path | None = None,
    overrides: dict[str, Any] | None = None,
    shared_with: Sequence[str] = (),
) -> BaseModel:
    """Load YAML config for a specific source.

    Args:
        source (str): Name of the data source, i.e. "entsoe".
        configs_dir (Path | None, optional): Path to the config directory.
            Defaults to rbc.config.loader.CONFIGS_DIR.
        overrides (dict | None, optional): Dict of overrides for config.
        shared_with (Sequence[str], optional): The other sources `overrides` is
            passed to, so that a key meant for one of them is not read as a typo
            (s. `check_overrides`).

    Returns:
        BaseModel: Config data as a Pydantic object.

    Raises:
        ValueError: If no config YAML file exists for the given source.
    """
    configs_dir = configs_dir or CONFIGS_DIR
    try:
        cfg_path = next(Path(configs_dir).rglob(f"{source}.yaml"))
    except StopIteration:
        raise ValueError(f"Source '{source}' is missing a YAML config file!")

    logger.info(f"Loading '{source}' YAML config...")
    cfg = yaml.safe_load(cfg_path.read_text()) or {}
    cfg = {"source": source, **cfg}

    try:
        schema = SCHEMA_REGISTRY[source]
    except KeyError:
        raise ValueError(f"Unknown source: {source}")

    if overrides:
        check_overrides(overrides, source, *shared_with)
        logger.info(f"Overriding config values in schemas: {list(overrides.keys())}")
        cfg = update_config(cfg, overrides)

    logger.info(f"Successfully loaded '{source}' YAML config file!")
    return schema.model_validate(cfg)


def check_overrides(overrides: Mapping[str, Any], *sources: str) -> None:
    """Check that every override key exists in one of the sources' schemas.

    Overrides are merged into the config dict before validation and the schemas
    accept extra keys, so a misspelled key would otherwise leave the YAML value in
    force without a word. Since a script passes one set of overrides to several
    schemas, a key counts as known when any of `sources` has it.

    Args:
        overrides (Mapping[str, Any]): Overrides, as `parse_key_value_pairs` nests
            them.
        *sources (str): The sources whose schemas the keys are checked against.

    Raises:
        ValueError: If a source has no schema, or if a key is in none of them.
    """
    # A caller may name itself among the sources it shares the overrides with.
    named = list(dict.fromkeys(sources))
    known: set[str] = set()
    for source in named:
        try:
            known |= schema_keys(SCHEMA_REGISTRY[source])
        except KeyError:
            raise ValueError(f"Unknown source: {source}")

    # A mapping field takes any sub-key, e.g. "healpix_max_level.era5_global".
    free = tuple(key.removesuffix("*") for key in known if key.endswith(".*"))
    if unknown := sorted(
        key
        for key in _dotted_keys(overrides)
        if key not in known and not key.startswith(free)
    ):
        raise ValueError(
            f"Unknown config override key(s) {unknown}: no schema of {named} has "
            f"them, so they would change nothing. Accepted keys: {sorted(known)}."
        )


def schema_keys(model: type[BaseModel], prefix: str = "") -> set[str]:
    """The override keys a config schema accepts, as dotted paths.

    A field holding a mapping, such as `healpix_max_level`, takes any sub-key and is
    written as `<field>.*`.

    Args:
        model (type[BaseModel]): The schema to read.
        prefix (str, optional): Dotted path of `model` within its parent schema.

    Returns:
        set[str]: The accepted keys.
    """
    keys: set[str] = set()
    for name, field in model.model_fields.items():
        path = f"{prefix}{name}"
        if (nested := _nested_schema(field.annotation)) is not None:
            keys |= schema_keys(nested, f"{path}.")
        elif get_origin(field.annotation) in (dict, Mapping):
            keys.add(f"{path}.*")
        else:
            keys.add(path)
    return keys


def _nested_schema(annotation: Any) -> type[BaseModel] | None:
    """The config schema a field holds, if it holds one.

    Args:
        annotation (Any): The field's type annotation.

    Returns:
        type[BaseModel] | None: The schema, or None for a plain field.
    """
    for candidate in (annotation, *get_args(annotation)):
        if isinstance(candidate, type) and issubclass(candidate, BaseModel):
            return candidate
    return None


def _dotted_keys(overrides: Mapping[str, Any], prefix: str = "") -> set[str]:
    """The keys of a nested override dict, as dotted paths.

    Args:
        overrides (Mapping[str, Any]): The overrides.
        prefix (str, optional): Dotted path of `overrides` within its parent.

    Returns:
        set[str]: One path per value.
    """
    keys: set[str] = set()
    for name, value in overrides.items():
        path = f"{prefix}{name}"
        if isinstance(value, dict):
            keys |= _dotted_keys(value, f"{path}.")
        else:
            keys.add(path)
    return keys


def update_config(base: dict, updates: dict) -> dict:
    """Update config dictionary with override values.

    Args:
        base (dict): Dict of YAML base config values
        updates (dict): Dict of override config values with which to update base

    Returns:
        dict: updated base dict
    """
    updated = base.copy()
    for k, v in updates.items():
        if isinstance(v, str) and v.lower() == "none":
            v = None
        if isinstance(v, dict) and isinstance(updated.get(k), dict):
            updated[k] = update_config(updated[k], v)
        else:
            updated[k] = v
    return updated


def parse_key_value_pairs(pairs: list[str]) -> dict[str, Any]:
    """Parse key-value pairs into nested dictionary.

    Args:
        pairs (list[str]): Key-value pairs, i.e. ['a.b=x', ...].

    Returns:
        dict[str, Any]: Nested dictionary of key-value pairs.

    Raises:
        ArgumentTypeError: If pairs are not provided in the correct format or if
        pairs were provided with keys that collide.
    """
    result: dict[str, Any] = {}
    if not pairs:
        return result

    for pair in pairs:
        if "=" not in pair:
            raise argparse.ArgumentTypeError(
                f"Invalid format '{pair}', expected key=value"
            )

        key_path, value = pair.split("=", 1)
        keys = key_path.split(".")
        current = result

        for i, k in enumerate(keys[:-1]):
            # Check for collisions: is the key already a non-dict value?
            if k in current and not isinstance(current[k], dict):
                raise argparse.ArgumentTypeError(
                    f"Conflict at '{'.'.join(keys[: i + 1])}': cannot overwrite key "
                    f"that is already a scalar with a dict."
                )

            current = current.setdefault(k, {})

        last_key = keys[-1]
        # Check for collisions: is the final key already a dictionary?
        if last_key in current and isinstance(current[last_key], dict):
            raise argparse.ArgumentTypeError(
                f"Conflict at '{key_path}': cannot overwrite a sub-dict with a scalar."
            )

        current[last_key] = value

    return result


def parse_release(release: str) -> str:
    """Check a release has the format `v<major>.<minor>.<patch>`.

    Args:
        release (str): The release, e.g. "v0.1.0".

    Returns:
        str: The release, unchanged.

    Raises:
        ArgumentTypeError: If the release isn't of that format.
    """
    if not RELEASE_PATTERN.fullmatch(release):
        raise argparse.ArgumentTypeError(
            f"Invalid release '{release}', expected v<major>.<minor>.<patch>, e.g. v0.1.0"
        )
    return release


def parse_period(period: str) -> str:
    """Check a period has the format of a year, month or day, as raw files are named.

    Args:
        period (str): The period, e.g. "2024" or "2025-03".

    Returns:
        str: The period, unchanged.

    Raises:
        ArgumentTypeError: If the period isn't of that format.
    """
    if not DATE_PATTERN.match(period):
        raise argparse.ArgumentTypeError(
            f"Invalid period '{period}', expected YYYY, YYYY-MM or YYYY-MM-DD, e.g. 2025-03"
        )
    return period
