"""Mappings shared by all energy operators.

Each operator defines its own `OPERATOR_INFO` in `rbc/energy/<sysop>/mappings.py`;
`OPERATOR_METADATA` in `rbc/coordinates/mappings.py` collects them by operator name.
"""

from typing import Literal, NotRequired, TypedDict


# ---------------------------------------------------------------------------
# SYSOPS DEFINITIONS - for coordinate finding (CF) and processing
# ---------------------------------------------------------------------------
class OperatorInfo(TypedDict):
    """Parameters describing operator info, with typesetting and which are required."""

    country: str
    name_matchable: bool  # whether name_col identifies single EGEs, so CF can run
    name_col: str
    name_str_style: NotRequired[Literal["real", "code"]]  # fuzzy matching strategy
    # "real" = spaced real place names -> exact match
    # "code" = special-char-divided code-like names -> partial match (lower fuzzy threshold)
    name_mapping: NotRequired[dict[str, str] | dict[str, dict[str, str]]]
    code_col: NotRequired[str]
    fuel_col: NotRequired[str]
    fuel_sub_col: NotRequired[str]  # extra fueltype information for refinement
    fuel_mapping: NotRequired[dict[str, str]]
    region_col: NotRequired[str]  # region specs for verifying locations
    region: NotRequired[
        str
    ]  # if sysop = not a country, its region (as in NaturalEarth)
    pipeline: NotRequired[str]
