"""Collect processing metadata for the point file, and build its file name.

The metadata says what the file contains and how it was made: sensor, track,
dates, the SLC and orbit files used, all software versions and the settings.
It is stored inside the Parquet file (and as a readable JSON file next to it),
so it cannot get separated from the data.

Sources, all optional:

- the displacement rasters: dates (always available),
- dolphin's config in the work directory: settings and the GSLC file list,
- ``dolphin.log``: the dolphin version,
- the GSLC files (HDF5) written by COMPASS: track, direction, satellites, SLC
  and orbit names, COMPASS/isce3/s1reader versions, posting, DEM.

The SLC and orbit files themselves are never read. If a source is missing,
for example because the GSLCs were not copied along with the dolphin output,
its fields are None and a warning is logged; the export still runs.
"""

import datetime
import importlib.metadata
import json
import logging
import os
import platform
import re
import subprocess
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import h5py
import yaml

from postprocessing.dolphin_outputs import DolphinOutputs
from postprocessing.timeseries_model import seasonal_terms_supported

logger = logging.getLogger(__name__)

# Key of the processing metadata in the Parquet file metadata.
METADATA_KEY = "insar_processing"
SIDECAR_SUFFIX = ".metadata.json"
METADATA_FORMAT_VERSION = "1"

# The pipeline writes this copy of the config; sweets and plain dolphin runs
# use other names, so any YAML file with a GSLC list is accepted as well.
PREFERRED_CONFIG_NAME = "dolphin_config_with_gslcs.yaml"
DOLPHIN_LOG_NAME = "dolphin.log"
DOLPHIN_VERSION_PATTERN = re.compile(r"Current running dolphin version: (?P<version>\S+)")

# OPERA burst IDs as used in GSLC file names, e.g. t073_154935_iw1_20220101.h5.
BURST_ID_PATTERN = re.compile(r"t(?P<track>\d{3})_\d{6}_(?P<swath>iw\d)", re.IGNORECASE)
STATIC_LAYERS_PREFIX = "static_layers"

# Environment variables with this prefix are copied into the "run" section,
# e.g. INSAR_RUN_WORKFLOW_NAME set by the Argo workflow.
RUN_ENVIRONMENT_PREFIX = "INSAR_RUN_"
# Set in the Docker image from the git commit it was built from.
GIT_COMMIT_VARIABLE = "POSTPROCESSING_GIT_COMMIT"

DIRECTION_ABBREVIATIONS = {"ascending": "ASC", "descending": "DES"}
FILE_NAME_SENSOR = "S1"
# Characters allowed in the area name part of the file name.
UNSAFE_NAME_CHARACTERS = re.compile(r"[^A-Za-z0-9-]+")
LIBRARIES = ("numpy", "pyarrow", "rasterio", "h5py", "pyproj", "shapely")


@dataclass(frozen=True)
class GslcInfo:
    """Metadata of one GSLC file, as written by COMPASS.

    Attributes
    ----------
    burst_id : str
        OPERA burst ID, e.g. ``t073_154935_iw1``.
    date : str
        Acquisition date, ``YYYY-MM-DD``.
    mission : str or None
        Satellite, e.g. ``S1A``.
    track : int or None
        Relative orbit number.
    direction : str or None
        ``Ascending`` or ``Descending``.
    slc : str or None
        Name of the SLC product the burst was cut from.
    orbit_files : list[str]
        Names of the orbit files used.
    orbit_type : str or None
        ``POEORB`` (precise) or ``RESORB`` (restituted).
    software : dict[str, str or None]
        COMPASS, isce3 and s1reader versions.
    x_posting_m, y_posting_m : float or None
        Pixel spacing of the GSLC in meters.
    epsg : int or None
        Projection of the GSLC.
    dem_file : str or None
        DEM path as given to COMPASS.
    """

    burst_id: str
    date: str
    mission: str | None
    track: int | None
    direction: str | None
    slc: str | None
    orbit_files: list[str]
    orbit_type: str | None
    software: dict[str, str | None]
    x_posting_m: float | None
    y_posting_m: float | None
    epsg: int | None
    dem_file: str | None


def _decode(value) -> str:
    """Return an HDF5 string value (bytes or str) as str."""
    return value.decode() if isinstance(value, bytes) else str(value)


def _read_value(h5_file: h5py.File, key: str):
    """Read a small dataset, or return None if it does not exist.

    Parameters
    ----------
    h5_file : h5py.File
        The open file.
    key : str
        Dataset path inside the file.

    Returns
    -------
    str, float, int, list[str] or None
        Strings are decoded; arrays of strings become lists.
    """
    if key not in h5_file:
        return None
    value = h5_file[key][()]
    if isinstance(value, (bytes, str)):
        return _decode(value)
    if hasattr(value, "tolist"):
        value = value.tolist()
    if isinstance(value, list):
        return [_decode(item) for item in value]
    return value


def read_gslc_info(gslc_file: Path) -> GslcInfo:
    """Read the metadata COMPASS writes into a GSLC file.

    Parameters
    ----------
    gslc_file : Path
        A GSLC ``.h5`` file (not a static layers file).

    Returns
    -------
    GslcInfo
        The metadata. Fields missing in the file are None.

    Raises
    ------
    OSError
        If the file cannot be opened as HDF5.
    """
    algorithms = "metadata/processing_information/algorithms"
    inputs = "metadata/processing_information/inputs"
    with h5py.File(gslc_file, "r") as h5_file:
        start_time = _read_value(h5_file, "identification/zero_doppler_start_time")
        orbit_files = _read_value(h5_file, f"{inputs}/orbit_files") or []
        runconfig_text = _read_value(h5_file, "metadata/processing_information/runconfig")
        y_spacing = _read_value(h5_file, "data/y_spacing")
        track = _read_value(h5_file, "identification/track_number")
        epsg = _read_value(h5_file, "data/projection")
        return GslcInfo(
            burst_id=_read_value(h5_file, "identification/burst_id") or gslc_file.stem,
            date=start_time[:10] if start_time else _date_from_file_name(gslc_file),
            mission=_read_value(h5_file, "identification/mission_id"),
            track=int(track) if track is not None else None,
            direction=_read_value(h5_file, "identification/orbit_pass_direction"),
            slc=_read_value(h5_file, f"{inputs}/l1_slc_files"),
            orbit_files=[orbit_files] if isinstance(orbit_files, str) else orbit_files,
            orbit_type=_read_value(h5_file, "metadata/orbit/orbit_type"),
            software={
                "compass": _read_value(h5_file, f"{algorithms}/COMPASS_version"),
                "isce3": _read_value(h5_file, f"{algorithms}/ISCE3_version"),
                "s1_reader": _read_value(h5_file, f"{algorithms}/s1_reader_version"),
            },
            x_posting_m=_read_value(h5_file, "data/x_spacing"),
            # Stored as a negative step (north to south); the posting is its size.
            y_posting_m=abs(y_spacing) if y_spacing is not None else None,
            epsg=int(epsg) if epsg is not None else None,
            dem_file=_dem_file_from_runconfig(runconfig_text),
        )


def _date_from_file_name(gslc_file: Path) -> str:
    """Return the ``YYYY-MM-DD`` date at the end of a GSLC file name."""
    text = gslc_file.stem[-8:]
    return f"{text[:4]}-{text[4:6]}-{text[6:]}"


def _dem_file_from_runconfig(runconfig_text: str | None) -> str | None:
    """Return the DEM path from the COMPASS runconfig stored in a GSLC."""
    if not runconfig_text:
        return None
    try:
        runconfig = yaml.safe_load(runconfig_text)
        return runconfig["runconfig"]["groups"]["dynamic_ancillary_file_group"]["dem_file"]
    except (yaml.YAMLError, KeyError, TypeError):
        return None


def find_dolphin_config(dolphin_dir: Path) -> tuple[Path, dict] | None:
    """Find and read the dolphin config in the work directory.

    Parameters
    ----------
    dolphin_dir : Path
        Dolphin's work directory.

    Returns
    -------
    tuple[Path, dict] or None
        The config file and its content, or None if no YAML file in the
        directory contains a ``cslc_file_list``.
    """
    candidates = sorted(dolphin_dir.glob("*.yaml"), key=lambda path: path.name != PREFERRED_CONFIG_NAME)
    for config_file in candidates:
        try:
            config = yaml.safe_load(config_file.read_text())
        except (OSError, yaml.YAMLError) as error:
            logger.warning("Cannot read %s: %s", config_file, error)
            continue
        if isinstance(config, dict) and "cslc_file_list" in config:
            return config_file, config
    return None


def read_dolphin_version(dolphin_dir: Path) -> str | None:
    """Return the dolphin version from ``dolphin.log``, or None if not found.

    Dolphin logs one JSON object per line and reports its version at the end
    of a run. The last reported version is used.

    Parameters
    ----------
    dolphin_dir : Path
        Dolphin's work directory.

    Returns
    -------
    str or None
        The version, e.g. ``0.42.9.post1.dev1+g1bd5ed6b5``.
    """
    log_file = dolphin_dir / DOLPHIN_LOG_NAME
    if not log_file.is_file():
        return None
    version = None
    with log_file.open(errors="replace") as lines:
        for line in lines:
            if "dolphin version" not in line:
                continue
            match = DOLPHIN_VERSION_PATTERN.search(_log_message(line))
            if match:
                version = match["version"]
    return version


def _log_message(line: str) -> str:
    """Return the message of a JSON log line, or the line itself if it is plain text."""
    try:
        record = json.loads(line)
    except json.JSONDecodeError:
        return line
    return str(record.get("message", "")) if isinstance(record, dict) else line


def gslc_files_from_config(config: dict) -> list[Path]:
    """Return the GSLC files listed in a dolphin config, without static layers.

    Parameters
    ----------
    config : dict
        The dolphin config.

    Returns
    -------
    list[Path]
        The GSLC files, as listed (they may no longer exist).
    """
    files = config.get("cslc_file_list") or []
    if isinstance(files, (str, Path)):
        # A newline-separated text file with the list, which dolphin also accepts.
        list_file = Path(files)
        files = list_file.read_text().split() if list_file.is_file() else []
    return [Path(file) for file in files if not Path(file).name.startswith(STATIC_LAYERS_PREFIX)]


def read_all_gslc_info(gslc_files: list[Path]) -> list[GslcInfo]:
    """Read the metadata of every GSLC that still exists.

    Parameters
    ----------
    gslc_files : list[Path]
        GSLC files from the dolphin config.

    Returns
    -------
    list[GslcInfo]
        One entry per readable file. Missing or unreadable files are skipped
        with one summarizing warning.
    """
    infos = []
    unreadable = []
    for gslc_file in gslc_files:
        try:
            infos.append(read_gslc_info(gslc_file))
        except OSError:
            unreadable.append(gslc_file)
    if unreadable:
        logger.warning(
            "%d of %d GSLC files are missing or unreadable (e.g. %s). Their SLC, "
            "orbit and COMPASS details are left out of the metadata.",
            len(unreadable), len(gslc_files), unreadable[0],
        )
    return infos


def postprocessing_version() -> str | None:
    """Return the git commit of this code, or None if it cannot be found.

    The Docker image stores the commit in ``POSTPROCESSING_GIT_COMMIT``. In a
    git checkout, the current commit is used, with ``-dirty`` added if there
    are uncommitted changes, because then the commit alone does not describe
    the code that ran.

    Returns
    -------
    str or None
        The commit hash.
    """
    if os.environ.get(GIT_COMMIT_VARIABLE):
        return os.environ[GIT_COMMIT_VARIABLE]
    repository = Path(__file__).resolve().parent.parent
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repository, capture_output=True,
            text=True, check=True,
        ).stdout.strip()
        changes = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=no"], cwd=repository,
            capture_output=True, text=True, check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None
    return f"{commit}-dirty" if changes else commit


def _library_versions() -> dict[str, str | None]:
    """Return the versions of Python and the main libraries used here."""
    versions = {"python": platform.python_version()}
    for library in LIBRARIES:
        try:
            versions[library] = importlib.metadata.version(library)
        except importlib.metadata.PackageNotFoundError:
            versions[library] = None
    return versions


def _single_value(values, description: str):
    """Return the one distinct value in ``values``, or None if there is none.

    Several distinct values are reported as a warning and returned as a sorted
    list, because they mean the run mixed inputs (e.g. two tracks).
    """
    distinct = sorted({value for value in values if value is not None})
    if not distinct:
        return None
    if len(distinct) > 1:
        logger.warning("The GSLCs have more than one %s: %s", description, distinct)
        return distinct
    return distinct[0]


def _burst_id_matches(burst_ids: list[str]) -> list[re.Match]:
    """Parse OPERA burst IDs; IDs in another format are skipped."""
    matches = (BURST_ID_PATTERN.fullmatch(burst_id) for burst_id in burst_ids)
    return [match for match in matches if match]


def _burst_ids_from_file_names(gslc_files: list[Path]) -> list[str]:
    """Return the burst IDs in GSLC file names, sorted and without repeats."""
    burst_ids = set()
    for gslc_file in gslc_files:
        match = BURST_ID_PATTERN.search(gslc_file.name)
        if match:
            burst_ids.add(match[0].lower())
    return sorted(burst_ids)


def _polarization(config: dict | None) -> str | None:
    """Return the polarization from dolphin's subdataset, e.g. ``/data/VV``."""
    subdataset = ((config or {}).get("input_options") or {}).get("subdataset")
    return Path(subdataset).name.upper() if subdataset else None


def _slc_list(gslc_infos: list[GslcInfo]) -> list[dict]:
    """List each SLC once (bursts of one SLC share it), sorted by date."""
    slcs = {}
    for info in gslc_infos:
        key = info.slc or f"{info.date} {info.mission}"
        slcs.setdefault(key, {
            "date": info.date,
            "mission": info.mission,
            "slc": info.slc,
            "orbit_files": info.orbit_files,
            "orbit_type": info.orbit_type,
        })
    return sorted(slcs.values(), key=lambda slc: (slc["date"], slc["slc"] or ""))


def collect_metadata(
    outputs: DolphinOutputs,
    dolphin_dir: Path,
    area_name: str | None = None,
    wavelength_m: float | None = None,
    excluded: list[str] | None = None,
) -> dict:
    """Collect everything known about how this dolphin run was made.

    Parameters
    ----------
    outputs : DolphinOutputs
        The rasters of the run, from ``find_dolphin_outputs``.
    dolphin_dir : Path
        Dolphin's work directory.
    area_name : str, optional
        Name of the area, e.g. ``vienna``.
    wavelength_m : float, optional
        Radar wavelength used for the export.
    excluded : list[str], optional
        Groups and columns left out of the export.

    Returns
    -------
    dict
        JSON-serializable metadata with the sections ``product``, ``software``,
        ``inputs``, ``settings`` and ``run``. Unknown values are None.
    """
    found_config = find_dolphin_config(dolphin_dir)
    config_file, config = found_config if found_config else (None, None)
    if config is None:
        logger.warning("No dolphin config found in %s. Settings and GSLC details "
                       "are left out of the metadata.", dolphin_dir)
    gslc_files = gslc_files_from_config(config) if config else []
    gslc_infos = read_all_gslc_info(gslc_files)
    first_gslc = gslc_infos[0] if gslc_infos else None

    burst_ids = sorted({info.burst_id for info in gslc_infos}) or _burst_ids_from_file_names(gslc_files)
    track = _single_value([info.track for info in gslc_infos], "track")
    if track is None:
        # Without readable GSLCs, the track still follows from the file names.
        track = _single_value([int(match["track"]) for match in _burst_id_matches(burst_ids)],
                              "track")
    dates = outputs.dates

    return {
        "metadata_format_version": METADATA_FORMAT_VERSION,
        "product": {
            "sensor": "Sentinel-1",
            "missions": sorted({info.mission for info in gslc_infos if info.mission}),
            "track": track,
            "orbit_direction": _single_value([info.direction for info in gslc_infos],
                                             "orbit direction"),
            "burst_ids": burst_ids,
            "polarization": _polarization(config),
            "area_name": area_name,
            "first_date": dates[0].isoformat(),
            "last_date": dates[-1].isoformat(),
            "reference_date": outputs.reference_date.isoformat(),
            "number_of_dates": len(dates),
            "dates": [date.isoformat() for date in dates],
        },
        "software": {
            "dolphin": read_dolphin_version(dolphin_dir),
            **(first_gslc.software if first_gslc else
               {"compass": None, "isce3": None, "s1_reader": None}),
            "postprocessing": postprocessing_version(),
            **_library_versions(),
        },
        "inputs": {
            "slcs": _slc_list(gslc_infos),
            "orbit_types": dict(Counter(info.orbit_type for info in gslc_infos
                                        if info.orbit_type)),
            "dem_file": _single_value([info.dem_file for info in gslc_infos], "DEM"),
            "mask_file": (config or {}).get("mask_file"),
        },
        "settings": {
            "compass": {
                "x_posting_m": first_gslc.x_posting_m if first_gslc else None,
                "y_posting_m": first_gslc.y_posting_m if first_gslc else None,
                "epsg": first_gslc.epsg if first_gslc else None,
            },
            "dolphin_config_file": config_file.name if config_file else None,
            "dolphin": config,
            "postprocessing": {
                "wavelength_m": wavelength_m,
                "excluded": sorted(excluded or []),
                # numpy returns its own bool type, which JSON cannot store.
                "seasonal_terms_fitted": bool(seasonal_terms_supported(dates)),
            },
        },
        "run": {
            "processed_at_utc": datetime.datetime.now(datetime.timezone.utc)
            .isoformat(timespec="seconds"),
            **{
                name.removeprefix(RUN_ENVIRONMENT_PREFIX).lower(): value
                for name, value in sorted(os.environ.items())
                if name.startswith(RUN_ENVIRONMENT_PREFIX)
            },
        },
    }


def clean_area_name(area_name: str) -> str:
    """Make an area name safe for file names, e.g. ``"Wien Nord"`` -> ``"Wien-Nord"``.

    Parameters
    ----------
    area_name : str
        The name as given.

    Returns
    -------
    str
        Letters, digits and hyphens only.

    Raises
    ------
    ValueError
        If nothing usable is left.
    """
    cleaned = UNSAFE_NAME_CHARACTERS.sub("-", area_name).strip("-")
    if not cleaned:
        raise ValueError(f"Area name {area_name!r} contains no letters or digits.")
    return cleaned


def build_output_name(metadata: dict) -> str:
    """Build the file name from the metadata.

    Pattern: ``S1_<ASC|DES>_<track>_<swaths>_<pol>_<first>_<last>_<area>.parquet``,
    e.g. ``S1_ASC_073_IW1-IW2_VV_20200105_20251229_vienna.parquet``. Parts that
    are unknown are left out, with a warning.

    Parameters
    ----------
    metadata : dict
        From ``collect_metadata``.

    Returns
    -------
    str
        The file name.
    """
    product = metadata["product"]
    direction = product["orbit_direction"]
    track = product["track"]
    swaths = sorted({match["swath"].upper() for match in _burst_id_matches(product["burst_ids"])})
    parts = {
        "orbit direction": DIRECTION_ABBREVIATIONS.get(direction.lower())
        if isinstance(direction, str) else None,
        "track": f"{track:03d}" if isinstance(track, int) else None,
        "subswaths": "-".join(swaths) or None,
        "polarization": product["polarization"],
    }
    missing = [description for description, part in parts.items() if part is None]
    if missing:
        logger.warning("Unknown %s: left out of the file name.", ", ".join(missing))

    name_parts = [FILE_NAME_SENSOR, *(part for part in parts.values() if part)]
    name_parts += [product["first_date"].replace("-", ""), product["last_date"].replace("-", "")]
    if product["area_name"]:
        name_parts.append(clean_area_name(product["area_name"]))
    return "_".join(name_parts) + ".parquet"


def write_sidecar(metadata: dict, output_file: Path) -> Path:
    """Write the metadata as readable JSON next to the point file.

    Parameters
    ----------
    metadata : dict
        From ``collect_metadata``.
    output_file : Path
        The ``.parquet`` file.

    Returns
    -------
    Path
        The written ``<name>.metadata.json`` file.
    """
    sidecar = output_file.with_name(output_file.stem + SIDECAR_SUFFIX)
    sidecar.write_text(json.dumps(metadata, indent=2, default=str) + "\n")
    return sidecar
