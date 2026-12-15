"""EIA MAPPINGS."""

from rbc.energy.utils.mappings import OperatorInfo

# ---------------------------------------------------------------------------
# Operator Definition (OPERATOR_INFO, for coordinate finding & processing)
# ---------------------------------------------------------------------------
# EIA's raw data, as coordinate finding reads it (s. OperatorInfo)
OPERATOR_INFO = OperatorInfo(
    country="United States",
    name_col="respondent-name",
    code_col="respondent",
    fuel_col="fueltype",
    name_matchable=False,  # a respondent is the operating company, not an EGE
)
