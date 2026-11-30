"""Write dolphin's results as one GeoParquet point file.

Every valid pixel of ``velocity.tif`` becomes one point at the pixel center. The
rasters are read block by block, so the whole area never has to fit in memory.
The EGMS-style model is fitted in the same loop, because the time series of the
block has been read already: this needs no second pass over the data.

The output is written to ``<output>.partial`` first and renamed at the end, so
an interrupted run never leaves a file that looks complete.
"""

import json
import logging
import math
from contextlib import ExitStack
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import rasterio
import shapely
from pyproj import CRS, Transformer
from rasterio.windows import Window

from postprocessing.attributes import (
    DISPLACEMENT,
    DISPLACEMENT_CRLB,
    MODEL,
    MODEL_COHERENCE,
    MODEL_COLUMNS,
    Attribute,
    displacement_column,
    displacement_crlb_column,
    select_attributes,
)
from postprocessing.dolphin_outputs import DolphinOutputs
from postprocessing.timeseries_model import (
    estimate_model_parameters,
    seasonal_terms_supported,
)

logger = logging.getLogger(__name__)

DEFAULT_BLOCK_SIZE = 512
GEOMETRY_COLUMN = "geometry"
GEOPARQUET_VERSION = "1.1.0"
PARQUET_COMPRESSION = "zstd"
WGS84 = 4326
MM_PER_M = 1000.0

# Dolphin writes the units into each raster. Radians mean no wavelength was set.
DISPLACEMENT_UNITS_TO_MM = {"meters": MM_PER_M, "millimeters": 1.0}
VELOCITY_UNITS_TO_MM_PER_YEAR = {"meters / year": MM_PER_M, "millimeters / year": 1.0}

# Columns read directly from one raster: column name -> DolphinOutputs field.
SINGLE_RASTER_COLUMNS = {
    "height": "height",
    "local_incidence_angle": "local_incidence_angle",
    "los_east": "los_east",
    "los_north": "los_north",
    "temporal_coherence": "temporal_coherence",
    "similarity": "similarity",
    "shp_count": "shp_counts",
    "is_ps": "ps_mask",
    "amp_dispersion": "amplitude_dispersion",
    "inversion_residual": "inversion_residuals",
    "conncomp_ok": "connected_components",
    "layover_shadow": "layover_shadow_mask",
}
LOS_UP_SOURCES = ("los_east", "los_north")


class ExportError(RuntimeError):
    """The point file cannot be written. The message explains why."""


def _grid_difference(
    reference: rasterio.DatasetReader, other: rasterio.DatasetReader
) -> str | None:
    """Describe how a raster's grid differs from the reference grid.

    Parameters
    ----------
    reference, other : rasterio.DatasetReader
        Open rasters.

    Returns
    -------
    str or None
        A message naming both grids, or None if size, transform and CRS match.
    """
    same = (
        reference.shape == other.shape
        and reference.transform.almost_equals(other.transform)
        and reference.crs == other.crs
    )
    if same:
        return None
    return (
        f"{other.name} is not on the grid of {reference.name}: "
        f"shape {other.shape} vs {reference.shape}, "
        f"transform {tuple(other.transform)[:6]} vs {tuple(reference.transform)[:6]}."
    )


def _check_same_grid(reference: rasterio.DatasetReader, other: rasterio.DatasetReader) -> None:
    """Check that a raster lies on exactly the same grid as the reference.

    Parameters
    ----------
    reference, other : rasterio.DatasetReader
        Open rasters.

    Raises
    ------
    ExportError
        If the size, transform or CRS differ.
    """
    difference = _grid_difference(reference, other)
    if difference:
        raise ExportError(difference)


def _units_factor(source: rasterio.DatasetReader, factors: dict[str, float]) -> float:
    """Return the factor that converts a raster's values to mm (or mm/year).

    Parameters
    ----------
    source : rasterio.DatasetReader
        Raster with a ``units`` tag written by dolphin.
    factors : dict[str, float]
        Known units and their conversion factors.

    Returns
    -------
    float
        The conversion factor.

    Raises
    ------
    ExportError
        If the units are missing or unknown, for example radians.
    """
    units = source.units[0]
    if units not in factors:
        raise ExportError(
            f"{source.name} has units {units!r}, expected one of {list(factors)}. "
            "Dolphin writes radians when input_options.wavelength is not set."
        )
    return factors[units]


def _read_block(source: rasterio.DatasetReader, window: Window) -> np.ndarray:
    """Read one block as float64, with NaN for no-data pixels."""
    block = source.read(1, window=window, masked=True)
    return block.astype(np.float64).filled(np.nan)


def _is_usable(path: Path | None, velocity: rasterio.DatasetReader) -> bool:
    """Check that an optional raster exists and lies on the velocity grid.

    Parameters
    ----------
    path : Path or None
        The raster, or None if it was not found.
    velocity : rasterio.DatasetReader
        The open velocity raster, which defines the output grid.

    Returns
    -------
    bool
        True if the raster can be used. A raster on another grid, for example
        geometry stitched with other strides, gets a warning.
    """
    if path is None:
        return False
    with rasterio.open(path) as source:
        difference = _grid_difference(velocity, source)
    if difference:
        logger.warning("Leaving out a raster. %s", difference)
    return difference is None


def _available_attributes(
    outputs: DolphinOutputs, selected: list[Attribute]
) -> list[Attribute]:
    """Drop the selected columns whose source rasters are missing or unusable.

    Parameters
    ----------
    outputs : DolphinOutputs
        The rasters found.
    selected : list[Attribute]
        The columns requested.

    Returns
    -------
    list[Attribute]
        The columns that can be written. A warning names every dropped column.
    """
    with rasterio.open(outputs.velocity) as velocity:
        usable = {
            field_name: _is_usable(getattr(outputs, field_name), velocity)
            for field_name in set(SINGLE_RASTER_COLUMNS.values())
        }
        crlb_usable = all(
            date in outputs.crlb_files and _is_usable(outputs.crlb_files[date], velocity)
            for date in outputs.displacement_files
        )

    def is_available(attribute: Attribute) -> bool:
        if attribute.name in SINGLE_RASTER_COLUMNS:
            return usable[SINGLE_RASTER_COLUMNS[attribute.name]]
        if attribute.name == "los_up":
            return all(usable[name] for name in LOS_UP_SOURCES)
        if attribute.group == DISPLACEMENT_CRLB:
            return crlb_usable
        return True

    available = [attribute for attribute in selected if is_available(attribute)]
    dropped = [a.name for a in selected if a not in available]
    if dropped:
        logger.warning(
            "Source rasters missing or unusable. Leaving out: %s", ", ".join(dropped)
        )
    return available


def _build_schema(
    attributes: list[Attribute],
    crs: rasterio.crs.CRS,
    file_metadata: dict[str, str] | None = None,
) -> pa.Schema:
    """Build the Parquet schema, including units and the GeoParquet metadata.

    Parameters
    ----------
    attributes : list[Attribute]
        The columns to write, without the geometry.
    crs : rasterio.crs.CRS
        CRS of the point coordinates.
    file_metadata : dict[str, str], optional
        Extra file-level entries, e.g. the processing metadata as JSON text.

    Returns
    -------
    pyarrow.Schema
        The schema. Each field stores its unit and description. The ``geo`` key
        follows the GeoParquet specification, so GIS tools find the geometry.
    """
    fields = [
        pa.field(
            attribute.name,
            attribute.data_type,
            metadata={"unit": attribute.unit, "description": attribute.description},
        )
        for attribute in attributes
    ]
    fields.append(pa.field(GEOMETRY_COLUMN, pa.binary()))
    geo_metadata = {
        "version": GEOPARQUET_VERSION,
        "primary_column": GEOMETRY_COLUMN,
        "columns": {
            GEOMETRY_COLUMN: {
                "encoding": "WKB",
                "geometry_types": ["Point"],
                "crs": CRS.from_wkt(crs.to_wkt()).to_json_dict(),
            }
        },
    }
    return pa.schema(fields, metadata={**(file_metadata or {}), "geo": json.dumps(geo_metadata)})


def _to_arrow_array(values: np.ndarray, data_type: pa.DataType) -> pa.Array:
    """Convert values with NaN for missing data to an Arrow array with nulls."""
    missing = np.isnan(values)
    if pa.types.is_integer(data_type):
        values = np.where(missing, 0, values)
    return pa.array(values.astype(data_type.to_pandas_dtype()), type=data_type, mask=missing)


class _OpenRasters:
    """All rasters needed for the selected columns, opened once.

    Attributes
    ----------
    velocity : rasterio.DatasetReader
        Defines the grid and which pixels become points.
    single : dict[str, rasterio.DatasetReader]
        Rasters for the single-raster columns, by column name.
    displacement : list[rasterio.DatasetReader]
        One per secondary date.
    crlb : list[rasterio.DatasetReader]
        One per secondary date, or empty if not needed.
    """

    def __init__(self, stack: ExitStack, outputs: DolphinOutputs, names: set[str],
                 groups: set[str]):
        def open_on_grid(path: Path) -> rasterio.DatasetReader:
            source = stack.enter_context(rasterio.open(path))
            _check_same_grid(self.velocity, source)
            return source

        self.velocity = stack.enter_context(rasterio.open(outputs.velocity))
        needed_single = {
            column for column in SINGLE_RASTER_COLUMNS if column in names
        } | (set(LOS_UP_SOURCES) if "los_up" in names else set())
        self.single = {
            column: open_on_grid(getattr(outputs, SINGLE_RASTER_COLUMNS[column]))
            for column in needed_single
        }
        needs_displacement = bool(groups & {DISPLACEMENT, MODEL, MODEL_COHERENCE})
        self.displacement = (
            [open_on_grid(path) for path in outputs.displacement_files.values()]
            if needs_displacement
            else []
        )
        self.crlb = (
            [open_on_grid(outputs.crlb_files[date]) for date in outputs.displacement_files]
            if DISPLACEMENT_CRLB in groups
            else []
        )


def _block_columns(
    rasters: _OpenRasters,
    outputs: DolphinOutputs,
    window: Window,
    velocity_block: np.ndarray,
    pixels: tuple[np.ndarray, np.ndarray],
    names: set[str],
    wavelength_m: float,
    seasonal: bool,
) -> dict[str, np.ndarray]:
    """Compute every selected column for the valid pixels of one block.

    Parameters
    ----------
    rasters : _OpenRasters
        The open rasters.
    outputs : DolphinOutputs
        The rasters found, for the dates.
    window : Window
        The block.
    velocity_block : np.ndarray
        Dolphin's velocity in this block, already read.
    pixels : tuple[np.ndarray, np.ndarray]
        Rows and columns of the valid pixels, relative to the block.
    names : set[str]
        Names of the selected columns.
    wavelength_m : float
        Radar wavelength in meters.
    seasonal : bool
        Whether the models include annual terms.

    Returns
    -------
    dict[str, np.ndarray]
        Values for each computed column, NaN for missing data. Position columns
        and the geometry are added by the caller.
    """
    rows, cols = pixels
    columns: dict[str, np.ndarray] = {}

    for column, source in rasters.single.items():
        columns[column] = _read_block(source, window)[rows, cols]
    if "los_up" in names:
        # Unit vector: the up component follows from the other two.
        horizontal = columns["los_east"] ** 2 + columns["los_north"] ** 2
        columns["los_up"] = np.sqrt(np.clip(1 - horizontal, 0, None))
    if "velocity_dolphin" in names:
        factor = _units_factor(rasters.velocity, VELOCITY_UNITS_TO_MM_PER_YEAR)
        columns["velocity_dolphin"] = velocity_block[rows, cols] * factor

    if rasters.displacement:
        factor = _units_factor(rasters.displacement[0], DISPLACEMENT_UNITS_TO_MM)
        secondary = [_read_block(source, window)[rows, cols] * factor
                     for source in rasters.displacement]
        # The reference date has zero displacement by definition.
        displacement_mm = np.column_stack([np.zeros(rows.size), *secondary])
        for date, values in zip(outputs.dates, displacement_mm.T):
            columns[displacement_column(date)] = values
        if names & MODEL_COLUMNS:
            columns |= estimate_model_parameters(
                outputs.dates, displacement_mm, wavelength_m, seasonal
            )

    if rasters.crlb:
        radians_to_mm = wavelength_m / (4 * math.pi) * MM_PER_M
        columns[displacement_crlb_column(outputs.reference_date)] = np.zeros(rows.size)
        for date, source in zip(outputs.displacement_files, rasters.crlb):
            columns[displacement_crlb_column(date)] = (
                _read_block(source, window)[rows, cols] * radians_to_mm
            )
    return columns


def _blocks(height: int, width: int, block_size: int):
    """Yield windows covering a raster, row by row."""
    for row_offset in range(0, height, block_size):
        for col_offset in range(0, width, block_size):
            yield Window(
                col_offset,
                row_offset,
                min(block_size, width - col_offset),
                min(block_size, height - row_offset),
            )


def export_points(
    outputs: DolphinOutputs,
    output_file: Path,
    wavelength_m: float,
    excluded: list[str] | None = None,
    block_size: int = DEFAULT_BLOCK_SIZE,
    overwrite: bool = False,
    file_metadata: dict[str, str] | None = None,
) -> int:
    """Write every valid pixel of dolphin's output as a point to GeoParquet.

    Parameters
    ----------
    outputs : DolphinOutputs
        The rasters of a dolphin run, from ``find_dolphin_outputs``.
    output_file : Path
        The ``.parquet`` file to write.
    wavelength_m : float
        Radar wavelength in meters, for the CRLB and model coherence columns.
    excluded : list[str], optional
        Groups and columns to leave out. See ``attributes.py``.
    block_size : int, optional
        Rows and columns read at a time.
    overwrite : bool, optional
        Replace ``output_file`` if it exists.
    file_metadata : dict[str, str], optional
        Extra file-level metadata entries (key -> text), stored next to the
        GeoParquet ``geo`` entry.

    Returns
    -------
    int
        Number of points written.

    Raises
    ------
    ExportError
        If the output exists and ``overwrite`` is False, a raster is not on the
        velocity grid, units are unknown, or there are no valid pixels.
    ValueError
        If ``excluded`` contains an unknown name.
    """
    if output_file.exists() and not overwrite:
        raise ExportError(f"{output_file} exists. Use --overwrite to replace it.")

    attributes = _available_attributes(outputs, select_attributes(outputs.dates, excluded))
    names = {attribute.name for attribute in attributes}
    groups = {attribute.group for attribute in attributes}

    seasonal = seasonal_terms_supported(outputs.dates)
    if names & MODEL_COLUMNS and not seasonal:
        logger.warning(
            "The dates span less than one year. Fitting the models without "
            "seasonal terms; the seasonal columns stay empty."
        )

    partial_file = output_file.with_name(f"{output_file.name}.partial")
    output_file.parent.mkdir(parents=True, exist_ok=True)
    point_count = 0
    try:
        with ExitStack() as stack:
            rasters = _OpenRasters(stack, outputs, names, groups)
            velocity = rasters.velocity
            schema = _build_schema(attributes, velocity.crs, file_metadata)
            to_wgs84 = Transformer.from_crs(
                CRS.from_wkt(velocity.crs.to_wkt()), WGS84, always_xy=True
            )
            writer = stack.enter_context(
                pq.ParquetWriter(partial_file, schema, compression=PARQUET_COMPRESSION)
            )

            windows = list(_blocks(velocity.height, velocity.width, block_size))
            for block_number, window in enumerate(windows, start=1):
                velocity_block = _read_block(velocity, window)
                pixels = np.nonzero(np.isfinite(velocity_block))
                if not pixels[0].size:
                    continue

                columns = _block_columns(rasters, outputs, window, velocity_block,
                                         pixels, names, wavelength_m, seasonal)
                rows = pixels[0] + int(window.row_off)
                cols = pixels[1] + int(window.col_off)
                x, y = rasterio.transform.xy(velocity.transform, rows, cols, offset="center")
                x, y = np.asarray(x), np.asarray(y)
                lon, lat = to_wgs84.transform(x, y)
                columns |= {
                    "point_id": rows.astype(np.int64) * velocity.width + cols,
                    "row": rows, "col": cols, "lon": lon, "lat": lat,
                }

                arrays = [
                    _to_arrow_array(np.asarray(columns[a.name], dtype=np.float64), a.data_type)
                    for a in attributes
                ]
                arrays.append(pa.array(shapely.to_wkb(shapely.points(x, y)), pa.binary()))
                writer.write_table(pa.Table.from_arrays(arrays, schema=schema))
                point_count += rows.size
                logger.info("Block %d of %d: %d points so far.",
                            block_number, len(windows), point_count)

        if point_count == 0:
            raise ExportError(f"{outputs.velocity} has no valid pixels.")
        partial_file.replace(output_file)
    finally:
        partial_file.unlink(missing_ok=True)

    logger.info("Wrote %d points with %d columns to %s",
                point_count, len(attributes) + 1, output_file)
    return point_count
