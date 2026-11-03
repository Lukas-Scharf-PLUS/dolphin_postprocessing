"""Tests for finding dolphin's rasters, including the ministack naming rules."""

import numpy as np
import pytest

from conftest import DATES, GRID_SHAPE, date_text, write_raster
from postprocessing.dolphin_outputs import (
    DolphinOutputError,
    find_dolphin_outputs,
    find_geometry_dir,
    find_ministack_product,
)

FIRST_SPAN = "20220101_20220125"
SECOND_SPAN = "20220206_20220302"
FULL_SPAN = "20220101_20220302"


def _touch(directory, name):
    """Create an empty file and return its path."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.touch()
    return path


def test_single_ministack_file_is_used(tmp_path):
    expected = _touch(tmp_path, f"temporal_coherence_{FIRST_SPAN}.tif")
    assert find_ministack_product(tmp_path, "temporal_coherence", "average") == expected


def test_combined_file_is_preferred_over_ministack_files(tmp_path):
    _touch(tmp_path, f"similarity_{FIRST_SPAN}.tif")
    _touch(tmp_path, f"similarity_{SECOND_SPAN}.tif")
    expected = _touch(tmp_path, f"similarity_full_{FULL_SPAN}.tif")
    assert find_ministack_product(tmp_path, "similarity", "full") == expected


def test_several_ministacks_without_combined_file_is_an_error(tmp_path):
    _touch(tmp_path, f"shp_counts_{FIRST_SPAN}.tif")
    _touch(tmp_path, f"shp_counts_{SECOND_SPAN}.tif")
    with pytest.raises(DolphinOutputError, match="no combined"):
        find_ministack_product(tmp_path, "shp_counts", "average")


def test_missing_ministack_product_is_none(tmp_path):
    assert find_ministack_product(tmp_path, "similarity", "full") is None


def test_finds_all_rasters_of_a_run(dolphin_dir):
    outputs = find_dolphin_outputs(dolphin_dir)
    assert outputs.dates == DATES
    assert outputs.temporal_coherence.name.startswith("temporal_coherence_")
    assert outputs.height == dolphin_dir / "geometry" / "height.tif"
    assert list(outputs.crlb_files) == DATES
    # Not written by the fixture, so optional and missing.
    assert outputs.inversion_residuals is None


def test_missing_timeseries_directory_is_an_error(tmp_path):
    with pytest.raises(DolphinOutputError, match="timeseries"):
        find_dolphin_outputs(tmp_path)


def test_several_reference_dates_are_an_error(dolphin_dir):
    other_reference = f"{date_text(DATES[1])}_{date_text(DATES[2])}.tif"
    write_raster(dolphin_dir / "timeseries" / other_reference,
                 np.zeros(GRID_SHAPE, dtype=np.float32))
    with pytest.raises(DolphinOutputError, match="several reference dates"):
        find_dolphin_outputs(dolphin_dir)


def test_geometry_next_to_dolphin_dir_is_found(tmp_path):
    """sweets writes geometry/ next to dolphin's work directory."""
    dolphin = tmp_path / "dolphin"
    dolphin.mkdir()
    (tmp_path / "geometry").mkdir()
    assert find_geometry_dir(dolphin) == tmp_path / "geometry"


def test_geometry_inside_dolphin_dir_is_preferred(tmp_path):
    (tmp_path / "geometry").mkdir()
    (tmp_path / "dolphin" / "geometry").mkdir(parents=True)
    assert find_geometry_dir(tmp_path / "dolphin") == tmp_path / "dolphin" / "geometry"
