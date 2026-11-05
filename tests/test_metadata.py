"""Tests for the processing metadata and the file name built from it."""

import json
import logging
import shutil

import pyarrow.parquet as pq
import pytest

from conftest import DOLPHIN_VERSION
from postprocessing.dolphin_outputs import find_dolphin_outputs
from postprocessing.export import export_points
from postprocessing.metadata import (
    METADATA_KEY,
    build_output_name,
    clean_area_name,
    collect_metadata,
    write_sidecar,
)

WAVELENGTH_M = 0.0555


def _collect(dolphin_dir, **options):
    """Collect the metadata of the run in ``dolphin_dir``."""
    return collect_metadata(find_dolphin_outputs(dolphin_dir), dolphin_dir, **options)


def test_file_name_describes_the_content(dolphin_run):
    metadata = _collect(dolphin_run, area_name="vienna")
    assert build_output_name(metadata) == "S1_ASC_073_IW1-IW2_VV_20220101_20220125_vienna.parquet"


def test_file_name_without_area_name(dolphin_run):
    assert build_output_name(_collect(dolphin_run)) == "S1_ASC_073_IW1-IW2_VV_20220101_20220125.parquet"


def test_product_and_software(dolphin_run):
    metadata = _collect(dolphin_run)
    product = metadata["product"]
    assert product["missions"] == ["S1A", "S1C"]
    assert product["track"] == 73
    assert product["orbit_direction"] == "Ascending"
    assert product["number_of_dates"] == 3
    software = metadata["software"]
    assert software["dolphin"] == DOLPHIN_VERSION
    assert (software["compass"], software["isce3"], software["s1_reader"]) == ("0.5.7", "0.25.8", "0.2.6")


def test_each_slc_is_listed_once_with_its_orbit(dolphin_run):
    inputs = _collect(dolphin_run)["inputs"]
    # Two bursts per date come from the same SLC; the static layers file is skipped.
    assert len(inputs["slcs"]) == 3
    assert inputs["slcs"][-1]["mission"] == "S1C"
    assert inputs["slcs"][-1]["orbit_type"] == "RESORB"
    assert inputs["orbit_types"] == {"POEORB": 4, "RESORB": 2}
    assert inputs["dem_file"] == "/work/input/dem/cop_dem.tif"


def test_settings_contain_dolphin_config_and_posting(dolphin_run):
    settings = _collect(dolphin_run, wavelength_m=WAVELENGTH_M, excluded=["model"])["settings"]
    assert settings["dolphin"]["input_options"]["subdataset"] == "/data/VV"
    assert (settings["compass"]["x_posting_m"], settings["compass"]["y_posting_m"]) == (5.0, 10.0)
    assert settings["postprocessing"]["excluded"] == ["model"]


def test_run_environment_variables_are_recorded(dolphin_run, monkeypatch):
    monkeypatch.setenv("INSAR_RUN_WORKFLOW_NAME", "insar-pipeline-x7k2p")
    assert _collect(dolphin_run)["run"]["workflow_name"] == "insar-pipeline-x7k2p"


def test_missing_gslcs_still_give_track_and_swaths(dolphin_run, tmp_path, caplog):
    shutil.rmtree(tmp_path / "gslcs")
    with caplog.at_level(logging.WARNING):
        metadata = _collect(dolphin_run)
        name = build_output_name(metadata)
    # The direction is only stored inside the GSLCs.
    assert name == "S1_073_IW1-IW2_VV_20220101_20220125.parquet"
    assert metadata["inputs"]["slcs"] == []
    assert metadata["software"]["compass"] is None
    assert "GSLC files are missing" in caplog.text


def test_run_without_config_uses_only_the_dates(dolphin_dir, caplog):
    with caplog.at_level(logging.WARNING):
        name = build_output_name(_collect(dolphin_dir))
    assert name == "S1_20220101_20220125.parquet"
    assert "No dolphin config" in caplog.text


def test_area_name_is_made_safe_for_file_names():
    assert clean_area_name("Wien Nord/Süd") == "Wien-Nord-S-d"
    with pytest.raises(ValueError):
        clean_area_name(" / ")


def test_metadata_is_stored_in_the_parquet_file_and_next_to_it(dolphin_run, tmp_path):
    metadata = _collect(dolphin_run)
    output_file = tmp_path / build_output_name(metadata)
    export_points(find_dolphin_outputs(dolphin_run), output_file, WAVELENGTH_M,
                  file_metadata={METADATA_KEY: json.dumps(metadata)})
    sidecar = write_sidecar(metadata, output_file)

    schema = pq.read_schema(output_file)
    stored = json.loads(schema.metadata[METADATA_KEY.encode()])
    assert stored["product"]["track"] == 73
    assert b"geo" in schema.metadata  # GeoParquet metadata is kept
    assert sidecar.name == output_file.stem + ".metadata.json"
    assert json.loads(sidecar.read_text()) == stored
