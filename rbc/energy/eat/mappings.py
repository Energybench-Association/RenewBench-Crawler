"""EAT MAPPINGS."""

from rbc.energy.utils.mappings import OperatorInfo

# ---------------------------------------------------------------------------
# Operator Definition (OPERATOR_INFO, for coordinate finding & processing)
# ---------------------------------------------------------------------------
# EAT's raw data, as coordinate finding reads it (s. OperatorInfo)
OPERATOR_INFO = OperatorInfo(  # todo: check if other name_str_style def required
    country="New Zealand",
    name_col="gen_code",
    fuel_col="fuel_code",
    name_matchable=True,
)
