"""Tests for writing the GeoParquet point file from a synthetic dolphin run."""

import logging

import geopandas as gpd
import numpy as np
import pyarrow.parquet as pq
import pytest
from rasterio.transform import from_origin

from conftest import GRID_SHAPE, write_raster
from postprocessing.dolphin_outputs import find_dolphin_outputs
from postprocessing.export import ExportError, export_points

WAVELENGTH_M = 0.0555


def _export(dolphin_dir, tmp_path, **options):
    """Export the run and read the result back with geopandas."""
    output_file = tmp_path / "points.parquet"
    count = export_points(find_dolphin_outputs(dolphin_dir), output_file,
                          WAVELENGTH_M, **options)
    return count, gpd.read_parquet(output_file)


def test_every_valid_velocity_pixel_becomes_a_point(dolphin_dir, tmp_path):
    count, points = _export(dolphin_dir, tmp_path)
    valid_pixels = GRID_SHAPE[0] * GRID_SHAPE[1] - 1  # pixel (0, 0) is no data
    assert count == len(points) == valid_pixels
    assert points.crs.to_epsg() == 32633
    assert points.point_id.is_unique
    assert 0 not in points.point_id.values


def test_values_are_converted_to_mm(dolphin_dir, tmp_path):
    _, points = _export(dolphin_dir, tmp_path)
    assert (points.D20220101 == 0).all()  # reference date
    np.testing.assert_allclose(points.D20220125, 2.0, rtol=1e-6)
    np.testing.assert_allclose(points.velocity_dolphin, 10.0, rtol=1e-6)
    expected_std = 0.1 * WAVELENGTH_M / (4 * np.pi) * 1000
    np.testing.assert_allclose(points.D20220125_crlb, expected_std, rtol=1e-3)


def test_point_lies_at_the_pixel_center(dolphin_dir, tmp_path):
    _, points = _export(dolphin_dir, tmp_path)
    first = points.sort_values("point_id").iloc[0]  # row 0, column 1
    assert (first.geometry.x, first.geometry.y) == (600_030, 5_339_990)


def test_geometry_and_ps_columns(dolphin_dir, tmp_path):
    _, points = _export(dolphin_dir, tmp_path)
    np.testing.assert_allclose(points.los_up, np.sqrt(1 - 0.36 - 0.01), rtol=1e-6)
    diagonal = points.row == points.col
    assert (points.is_ps[diagonal] == 1).all()
    assert (points.is_ps[~diagonal] == 0).all()


def test_units_are_stored_in_the_file(dolphin_dir, tmp_path):
    _export(dolphin_dir, tmp_path)
    field = pq.read_schema(tmp_path / "points.parquet").field("mean_velocity")
    assert field.metadata[b"unit"] == b"mm/year"


def test_excluded_and_missing_columns_are_left_out(dolphin_dir, tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        _, points = _export(dolphin_dir, tmp_path, excluded=["displacement_crlb"])
    assert "D20220125_crlb" not in points.columns
    # The fixture has no unw_inversion_residuals.tif.
    assert "inversion_residual" not in points.columns
    assert "inversion_residual" in caplog.text


def test_raster_on_another_grid_is_left_out(dolphin_dir, tmp_path, caplog):
    coarser = from_origin(600_000, 5_340_000, 30, 30)
    write_raster(dolphin_dir / "geometry" / "height.tif",
                 np.ones(GRID_SHAPE, dtype=np.float32), transform=coarser)
    with caplog.at_level(logging.WARNING):
        _, points = _export(dolphin_dir, tmp_path)
    assert "height" not in points.columns
    assert "not on the grid" in caplog.text


def test_existing_output_is_not_replaced_by_default(dolphin_dir, tmp_path):
    _export(dolphin_dir, tmp_path)
    with pytest.raises(ExportError, match="--overwrite"):
        _export(dolphin_dir, tmp_path)
    count, _ = _export(dolphin_dir, tmp_path, overwrite=True)
    assert count > 0


def test_radians_are_rejected_and_no_partial_file_is_left(dolphin_dir, tmp_path):
    displacement = sorted((dolphin_dir / "timeseries").glob("2022*_*.tif"))[0]
    write_raster(displacement, np.ones(GRID_SHAPE, dtype=np.float32), units="radians")
    with pytest.raises(ExportError, match="wavelength"):
        _export(dolphin_dir, tmp_path)
    assert list(tmp_path.glob("points.parquet*")) == []
