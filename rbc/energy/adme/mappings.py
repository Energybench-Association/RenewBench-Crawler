"""ADME MAPPINGS."""

from rbc.energy.utils.mappings import OperatorInfo

# ---------------------------------------------------------------------------
# Operator Definition (OPERATOR_INFO, for coordinate finding & processing)
# ---------------------------------------------------------------------------
# ADME's raw data, as coordinate finding reads it (s. OperatorInfo)
OPERATOR_INFO = OperatorInfo(  # todo: check if other name_str_style def required
    country="Uruguay",
    name_col="",  # double-column format, no clear name
    name_matchable=True,
)
