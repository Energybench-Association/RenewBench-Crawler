"""SPATIAL.

Location handling shared by the energy processors and coordinate finding (distances, sites).
"""

import numpy as np
import pandas as pd

MAX_SITE_KM = 1.0  # how far apart the points of one site may lie


def get_distance_km(
    a: tuple[float | None, float | None], b: tuple[float | None, float | None]
) -> float | None:
    """Give the great-circle distance between two points in km (haversine formula).

    Args:
        a (tuple[float | None, float | None]): The one point (lat, lon).
        b (tuple[float | None, float | None]): The other point (lat, lon).

    Returns:
        float | None: Their distance in km, None if a coordinate is missing.
    """
    values = [*a, *b]
    if any(pd.isna(v) for v in values):
        return None

    phi1, lam1, phi2, lam2 = np.radians(np.asarray(values, dtype=float))
    h = (
        np.sin((phi2 - phi1) / 2) ** 2
        + np.cos(phi1) * np.cos(phi2) * np.sin((lam2 - lam1) / 2) ** 2
    )
    return float(2 * 6371.0 * np.arcsin(np.sqrt(h)))  # 6371.0 = earth radius in km
