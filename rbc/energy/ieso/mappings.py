"""IESO MAPPINGS."""

from rbc.energy.utils.mappings import OperatorInfo

# ---------------------------------------------------------------------------
# Operator Definition (OPERATOR_INFO, for coordinate finding & processing)
# ---------------------------------------------------------------------------
# IESO's raw data, as coordinate finding reads it (s. OperatorInfo)
OPERATOR_INFO = OperatorInfo(
    country="Canada",
    region="Ontario",
    name_col="Generator",
    fuel_col="Fuel Type",
    name_matchable=True,  # its Ontario Energy Map covers only part of the EGEs
)
