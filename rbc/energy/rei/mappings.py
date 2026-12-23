"""REI MAPPINGS."""

from rbc.energy.utils.mappings import OperatorInfo

# ---------------------------------------------------------------------------
# Operator Definition (OPERATOR_INFO, for coordinate finding & processing)
# ---------------------------------------------------------------------------
# REI's raw data, as coordinate finding reads it (s. OperatorInfo)
OPERATOR_INFO = OperatorInfo(
    country="Japan",
    name_col="",
    name_matchable=False,  # reported per prefecture, never per EGE
)
