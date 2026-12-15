"""EPIAS MAPPINGS."""

from rbc.energy.utils.mappings import OperatorInfo

# ---------------------------------------------------------------------------
# Operator Definition (OPERATOR_INFO, for coordinate finding & processing)
# ---------------------------------------------------------------------------
# EPIAS's raw data, as coordinate finding reads it (s. OperatorInfo)
OPERATOR_INFO = OperatorInfo(  # todo: check if other name_str_style def required
    country="Türkiye",
    name_col="powerPlantName",
    name_matchable=True,
)
