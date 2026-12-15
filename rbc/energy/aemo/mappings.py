"""AEMO MAPPINGS."""

from rbc.energy.utils.mappings import OperatorInfo

# ---------------------------------------------------------------------------
# Operator Definition (OPERATOR_INFO, for coordinate finding & processing)
# ---------------------------------------------------------------------------
# AEMO's raw data, as coordinate finding reads it (s. OperatorInfo)
OPERATOR_INFO = OperatorInfo(
    name_matchable=False,  # its generation data already carries lat/lon per EGE
    country="Australia",
    name_col="unit_code",
    fuel_col="unit_fueltech_id",
    time_col="timestamp",
    value_col="value",
)
