"""Shared test helpers: write small rasters laid out like a dolphin work directory."""

import datetime
import json

import h5py
import numpy as np
import pytest
import rasterio
import yaml
from rasterio.transform import from_origin

# A tiny UTM 33N grid near Vienna, with 20 m pixels.
GRID_SHAPE = (4, 5)
GRID_TRANSFORM = from_origin(600_000, 5_340_000, 20, 20)
UTM_33N = "EPSG:32633"
DATES = [
    datetime.date(2022, 1, 1),
    datetime.date(2022, 1, 13),
    datetime.date(2022, 1, 25),
]


def write_raster(path, values, nodata=None, units=None, transform=GRID_TRANSFORM):
    """Write a one-band GeoTIFF, creating its directory.

    Parameters
    ----------
    path : Path
        Output file.
    values : np.ndarray
        2D array. Its dtype becomes the raster type.
    nodata : float, optional
        No-data value.
    units : str, optional
        Value for the band's units, as dolphin writes it.
    transform : affine.Affine, optional
        Grid transform. Defaults to the shared test grid.

    Returns
    -------
    Path
        The written file.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with rasterio.open(
        path, "w", driver="GTiff", height=values.shape[0], width=values.shape[1],
        count=1, dtype=values.dtype, crs=UTM_33N, transform=transform, nodata=nodata,
    ) as raster:
        raster.write(values, 1)
        if units:
            raster.units = (units,)
    return path


def date_text(date):
    """Format a date as dolphin does in file names."""
    return f"{date:%Y%m%d}"


@pytest.fixture
def dolphin_dir(tmp_path):
    """A minimal dolphin work directory with one ministack and full geometry.

    Displacement grows by 1 mm per date everywhere. Pixel (0, 0) is no data.
    """
    root = tmp_path / "dolphin"
    reference = date_text(DATES[0])
    span = f"{reference}_{date_text(DATES[-1])}"
    ones = np.ones(GRID_SHAPE, dtype=np.float32)

    velocity = ones * 0.01
    velocity[0, 0] = 0  # dolphin's no-data value
    write_raster(root / "timeseries" / "velocity.tif", velocity, nodata=0,
                 units="meters / year")
    for index, date in enumerate(DATES[1:], start=1):
        write_raster(root / "timeseries" / f"{reference}_{date_text(date)}.tif",
                     ones * index * 0.001, nodata=0, units="meters")
    for date in DATES:
        write_raster(root / "interferograms" / f"crlb_{date_text(date)}.tif",
                     ones * 0.1, nodata=0)

    interferograms = root / "interferograms"
    write_raster(interferograms / f"temporal_coherence_{span}.tif", ones * 0.9, nodata=0)
    write_raster(interferograms / f"similarity_{span}.tif", ones * 0.8, nodata=0)
    write_raster(interferograms / f"shp_counts_{span}.tif",
                 np.full(GRID_SHAPE, 50, dtype=np.uint16), nodata=0)
    write_raster(interferograms / "ps_mask_looked.tif",
                 np.eye(*GRID_SHAPE, dtype=np.uint8), nodata=255)

    geometry = root / "geometry"
    write_raster(geometry / "height.tif", ones * 200)
    write_raster(geometry / "los_east.tif", ones * -0.6, nodata=0)
    write_raster(geometry / "los_north.tif", ones * -0.1, nodata=0)
    write_raster(geometry / "local_incidence_angle.tif", ones * 35, nodata=0)
    return root


BURST_IDS = ["t073_154935_iw1", "t073_154935_iw2"]
DOLPHIN_VERSION = "0.42.9.post1.dev1+g1bd5ed6b5"


def write_gslc(path, burst_id, date, mission="S1A", orbit_type="POEORB"):
    """Write an HDF5 file with the metadata fields COMPASS writes into a GSLC.

    Parameters
    ----------
    path : Path
        Output file.
    burst_id : str
        OPERA burst ID.
    date : datetime.date
        Acquisition date.
    mission : str, optional
        Satellite.
    orbit_type : str, optional
        ``POEORB`` or ``RESORB``.

    Returns
    -------
    Path
        The written file.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    slc = f"{mission}_IW_SLC__1SDV_{date_text(date)}T164306_{date_text(date)}T164334_041270_04E7B4_0CF8"
    runconfig = {"runconfig": {"groups": {"dynamic_ancillary_file_group": {
        "dem_file": "/work/input/dem/cop_dem.tif"}}}}
    algorithms = "metadata/processing_information/algorithms"
    with h5py.File(path, "w") as h5_file:
        h5_file["identification/burst_id"] = burst_id
        h5_file["identification/mission_id"] = mission
        h5_file["identification/track_number"] = 73
        h5_file["identification/orbit_pass_direction"] = "Ascending"
        h5_file["identification/zero_doppler_start_time"] = f"{date} 16:43:12.675515"
        h5_file[f"{algorithms}/COMPASS_version"] = "0.5.7"
        h5_file[f"{algorithms}/ISCE3_version"] = "0.25.8"
        h5_file[f"{algorithms}/s1_reader_version"] = "0.2.6"
        h5_file["metadata/processing_information/inputs/l1_slc_files"] = slc
        h5_file["metadata/processing_information/inputs/orbit_files"] = [
            f"{mission}_OPER_AUX_{orbit_type}_OPOD_{date_text(date)}.EOF".encode()]
        h5_file["metadata/processing_information/runconfig"] = yaml.safe_dump(runconfig)
        h5_file["metadata/orbit/orbit_type"] = orbit_type
        h5_file["data/x_spacing"] = 5.0
        h5_file["data/y_spacing"] = -10.0
        h5_file["data/projection"] = 32633
    return path


@pytest.fixture
def dolphin_run(dolphin_dir, tmp_path):
    """The dolphin work directory plus GSLCs, config and log, as the pipeline writes them.

    The last date is an S1C acquisition with a restituted (RESORB) orbit.
    """
    gslc_files = []
    for date in DATES:
        mission, orbit_type = ("S1C", "RESORB") if date == DATES[-1] else ("S1A", "POEORB")
        for burst_id in BURST_IDS:
            gslc_files.append(write_gslc(
                tmp_path / "gslcs" / burst_id / date_text(date) / f"{burst_id}_{date_text(date)}.h5",
                burst_id, date, mission, orbit_type,
            ))
    static_layers = tmp_path / "gslcs" / BURST_IDS[0] / "static_layers_t073_154935_iw1.h5"
    config = {
        "input_options": {"subdataset": "/data/VV"},
        "mask_file": "/work/input/watermask/watermask.tif",
        "work_directory": str(dolphin_dir),
        "cslc_file_list": [str(path) for path in gslc_files] + [str(static_layers)],
    }
    (dolphin_dir / "dolphin_config_with_gslcs.yaml").write_text(yaml.safe_dump(config))
    log_lines = [
        {"message": "Running wrapped phase estimation", "level": "INFO"},
        {"message": f"Current running dolphin version: {DOLPHIN_VERSION}", "level": "INFO"},
    ]
    (dolphin_dir / "dolphin.log").write_text("\n".join(json.dumps(line) for line in log_lines))
    return dolphin_dir
