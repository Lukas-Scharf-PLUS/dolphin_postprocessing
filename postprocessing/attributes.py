"""The columns of the point file: names, groups, units and descriptions.

Every column belongs to a group. ``--exclude`` takes group names or single column
names, so for example ``--exclude displacement_crlb`` leaves out all per-date
CRLB columns. ``point_id`` and the point geometry are always written.

The per-date columns are generated from the acquisition dates:
``D<YYYYMMDD>`` (displacement) and ``D<YYYYMMDD>_crlb`` (Cramér-Rao lower bound
on its standard deviation).
"""

import datetime
from dataclasses import dataclass

import pyarrow as pa


@dataclass(frozen=True)
class Attribute:
    """One column of the point file.

    Attributes
    ----------
    name : str
        Column name.
    group : str
        Group name, usable with ``--exclude``.
    data_type : pyarrow.DataType
        Column type in the Parquet file.
    unit : str
        Unit, or an empty string for unitless values.
    description : str
        What the value means, stored in the Parquet file.
    """

    name: str
    group: str
    data_type: pa.DataType
    unit: str
    description: str


# Group names.
POSITION = "position"
GEOMETRY = "geometry"
PHASE_LINKING = "phase_linking"
PERSISTENT_SCATTERERS = "persistent_scatterers"
QUALITY_FLAGS = "quality_flags"
DOLPHIN_VELOCITY = "dolphin_velocity"
MODEL = "model"
MODEL_COHERENCE = "model_coherence"
DISPLACEMENT = "displacement"
DISPLACEMENT_CRLB = "displacement_crlb"

POINT_ID = "point_id"

FIXED_ATTRIBUTES = (
    Attribute(POINT_ID, POSITION, pa.int64(), "",
              "Raster row * raster width + raster column. Stable for one output grid."),
    Attribute("row", POSITION, pa.int32(), "pixel", "Row in dolphin's output grid."),
    Attribute("col", POSITION, pa.int32(), "pixel", "Column in dolphin's output grid."),
    Attribute("lon", POSITION, pa.float64(), "deg", "Longitude (WGS84)."),
    Attribute("lat", POSITION, pa.float64(), "deg", "Latitude (WGS84)."),
    Attribute("height", GEOMETRY, pa.float32(), "m",
              "DEM height on the output grid, in the DEM's vertical reference."),
    Attribute("local_incidence_angle", GEOMETRY, pa.float32(), "deg",
              "Angle between the line of sight and the terrain normal."),
    Attribute("los_east", GEOMETRY, pa.float32(), "",
              "East component of the unit vector from ground to satellite."),
    Attribute("los_north", GEOMETRY, pa.float32(), "",
              "North component of the unit vector from ground to satellite."),
    Attribute("los_up", GEOMETRY, pa.float32(), "",
              "Up component of the unit vector from ground to satellite."),
    Attribute("temporal_coherence", PHASE_LINKING, pa.float32(), "",
              "Dolphin's phase linking temporal coherence, averaged over ministacks."),
    Attribute("similarity", PHASE_LINKING, pa.float32(), "",
              "Phase similarity to neighboring pixels, over the whole time series."),
    Attribute("shp_count", PHASE_LINKING, pa.int32(), "",
              "Statistically homogeneous pixels used in the estimation window."),
    Attribute("is_ps", PERSISTENT_SCATTERERS, pa.int8(), "",
              "1 if at least one full-resolution PS pixel lies in this output pixel."),
    Attribute("amp_dispersion", PERSISTENT_SCATTERERS, pa.float32(), "",
              "Lowest amplitude dispersion in this output pixel. Lower is more PS-like."),
    Attribute("inversion_residual", QUALITY_FLAGS, pa.float32(), "rad",
              "Residual of the network inversion. High values point to unwrapping errors."),
    Attribute("conncomp_ok", QUALITY_FLAGS, pa.int8(), "",
              "1 if the pixel lies in a valid connected component in every interferogram."),
    Attribute("layover_shadow", QUALITY_FLAGS, pa.int8(), "",
              "0 = none, 1 = shadow, 2 = layover, 3 = shadow and layover."),
    Attribute("velocity_dolphin", DOLPHIN_VELOCITY, pa.float32(), "mm/year",
              "Dolphin's velocity: linear fit without seasonal term or reference date."),
    Attribute("mean_velocity", MODEL, pa.float32(), "mm/year",
              "EGMS: linear term of a linear + seasonal model."),
    Attribute("mean_velocity_std", MODEL, pa.float32(), "mm/year",
              "EGMS: standard deviation of mean_velocity."),
    Attribute("acceleration", MODEL, pa.float32(), "mm/year^2",
              "EGMS: twice the quadratic coefficient of a quadratic + seasonal model."),
    Attribute("acceleration_std", MODEL, pa.float32(), "mm/year^2",
              "EGMS: standard deviation of acceleration."),
    Attribute("seasonality", MODEL, pa.float32(), "mm",
              "EGMS: amplitude of the annual term of a cubic + seasonal model."),
    Attribute("seasonality_std", MODEL, pa.float32(), "mm",
              "EGMS: standard deviation of seasonality (Rayleigh distribution)."),
    Attribute("season_peak_doy", MODEL, pa.float32(), "day",
              "Day of the year (0 = 1 January) when the annual term peaks toward the satellite."),
    Attribute("season_peak_doy_std", MODEL, pa.float32(), "day",
              "Standard deviation of season_peak_doy. Unreliable when seasonality is small."),
    Attribute("rmse", MODEL, pa.float32(), "mm",
              "EGMS: root mean square of the cubic + seasonal model residuals."),
    Attribute("model_temporal_coherence", MODEL_COHERENCE, pa.float32(), "",
              "EGMS-style temporal coherence of the linear + seasonal model residuals."),
)

GROUPS = tuple(dict.fromkeys(
    [attribute.group for attribute in FIXED_ATTRIBUTES]
    + [DISPLACEMENT, DISPLACEMENT_CRLB]
))
ALWAYS_WRITTEN = {POINT_ID}
# Columns that need the time-series model fit.
MODEL_COLUMNS = frozenset(
    attribute.name
    for attribute in FIXED_ATTRIBUTES
    if attribute.group in (MODEL, MODEL_COHERENCE)
)


def displacement_column(date: datetime.date) -> str:
    """Return the displacement column name for a date, e.g. ``D20230108``."""
    return f"D{date:%Y%m%d}"


def displacement_crlb_column(date: datetime.date) -> str:
    """Return the CRLB column name for a date."""
    return f"{displacement_column(date)}_crlb"


def date_attributes(dates: list[datetime.date]) -> list[Attribute]:
    """Create the per-date columns.

    Parameters
    ----------
    dates : list[datetime.date]
        All acquisition dates, starting with the reference date.

    Returns
    -------
    list[Attribute]
        All displacement columns, then all CRLB columns.
    """
    displacement = [
        Attribute(displacement_column(date), DISPLACEMENT, pa.float32(), "mm",
                  "Line-of-sight displacement since the reference date, "
                  "positive toward the satellite.")
        for date in dates
    ]
    std = [
        Attribute(displacement_crlb_column(date), DISPLACEMENT_CRLB, pa.float32(), "mm",
                  "Cramér-Rao lower bound on the phase-linking standard deviation, in mm. "
                  "A lower bound only: the actual uncertainty is larger, and unwrapping, "
                  "referencing, atmospheric and correction errors are not included.")
        for date in dates
    ]
    return displacement + std


def select_attributes(
    dates: list[datetime.date], excluded: list[str] | None = None
) -> list[Attribute]:
    """Return the columns to write, without the excluded groups and columns.

    Parameters
    ----------
    dates : list[datetime.date]
        All acquisition dates, starting with the reference date.
    excluded : list[str], optional
        Group names and fixed column names to leave out.

    Returns
    -------
    list[Attribute]
        The selected columns, in output order.

    Raises
    ------
    ValueError
        If a name is neither a group nor a fixed column, or cannot be excluded.
    """
    excluded = set(excluded or [])
    fixed_names = {attribute.name for attribute in FIXED_ATTRIBUTES}

    unknown = sorted(excluded - set(GROUPS) - fixed_names)
    if unknown:
        raise ValueError(
            f"Cannot exclude {unknown}: not a group or column. "
            f"Groups: {list(GROUPS)}. Columns: {sorted(fixed_names)}."
        )
    always_written = sorted(excluded & ALWAYS_WRITTEN)
    if always_written:
        raise ValueError(f"{always_written} are always written.")

    return [
        attribute
        for attribute in [*FIXED_ATTRIBUTES, *date_attributes(dates)]
        if attribute.name not in excluded and attribute.group not in excluded
    ]
