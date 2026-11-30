"""Find the rasters in a dolphin work directory that become point attributes.

File names depend on the run. With one ministack, dolphin writes for example
``temporal_coherence_<span>.tif``. With several, it writes one such file per
ministack plus ``temporal_coherence_average_<span>.tif``. The rule used here
follows dolphin's ``workflows/sequential.py``: use the averaged (or "full")
file if it exists, otherwise the only file there is.

Only the displacement time series and ``velocity.tif`` are required. Every other
raster is optional: if it is missing, its attributes are left out with a warning.
"""

import datetime
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

DATE_FORMAT = "%Y%m%d"
DATE_PAIR_PATTERN = re.compile(r"(?P<reference>\d{8})_(?P<secondary>\d{8})")
CRLB_PATTERN = re.compile(r"crlb_(?P<date>\d{8})")

INTERFEROGRAM_DIRECTORY = "interferograms"
TIMESERIES_DIRECTORY = "timeseries"
GEOMETRY_DIRECTORY = "geometry"

# Ministack products: file prefix, and the tag dolphin adds to the combined file.
TEMPORAL_COHERENCE = ("temporal_coherence", "average")
SHP_COUNTS = ("shp_counts", "average")
SIMILARITY = ("similarity", "full")


class DolphinOutputError(RuntimeError):
    """The dolphin output is missing or cannot be interpreted."""


@dataclass(frozen=True)
class DolphinOutputs:
    """Paths of the dolphin rasters used for the point export.

    Optional rasters are None when they do not exist. All paths point to rasters
    on dolphin's output grid.

    Attributes
    ----------
    reference_date : datetime.date
        The date all displacements are relative to.
    displacement_files : dict[datetime.date, Path]
        One displacement raster per secondary date, sorted by date.
    velocity : Path
        Dolphin's linear velocity.
    temporal_coherence, similarity, shp_counts : Path or None
        Phase linking quality, combined over all ministacks.
    ps_mask, amplitude_dispersion : Path or None
        PS selection, on the output grid ("looked").
    inversion_residuals, connected_components : Path or None
        Quality of the network inversion and of the unwrapping.
    crlb_files : dict[datetime.date, Path]
        Cramér-Rao lower bound on the phase standard deviation per date. Empty if not written.
    height, local_incidence_angle, los_east, los_north, layover_shadow_mask : Path or None
        Stitched static layers from the geometry directory.
    """

    reference_date: datetime.date
    displacement_files: dict[datetime.date, Path]
    velocity: Path
    temporal_coherence: Path | None = None
    similarity: Path | None = None
    shp_counts: Path | None = None
    ps_mask: Path | None = None
    amplitude_dispersion: Path | None = None
    inversion_residuals: Path | None = None
    connected_components: Path | None = None
    crlb_files: dict[datetime.date, Path] = field(default_factory=dict)
    height: Path | None = None
    local_incidence_angle: Path | None = None
    los_east: Path | None = None
    los_north: Path | None = None
    layover_shadow_mask: Path | None = None

    @property
    def dates(self) -> list[datetime.date]:
        """All acquisition dates, starting with the reference date."""
        return [self.reference_date, *self.displacement_files]


def parse_date(text: str) -> datetime.date:
    """Convert a ``YYYYMMDD`` string to a date.

    Parameters
    ----------
    text : str
        Date as written in dolphin's file names.

    Returns
    -------
    datetime.date
        The date.
    """
    return datetime.datetime.strptime(text, DATE_FORMAT).date()


def find_displacement_files(
    timeseries_dir: Path,
) -> tuple[datetime.date, dict[datetime.date, Path]]:
    """Find the displacement rasters ``<reference>_<secondary>.tif``.

    Parameters
    ----------
    timeseries_dir : Path
        Dolphin's ``timeseries`` directory.

    Returns
    -------
    tuple[datetime.date, dict[datetime.date, Path]]
        The reference date, and one raster per secondary date, sorted by date.

    Raises
    ------
    DolphinOutputError
        If there are no rasters, or they do not share one reference date.
    """
    pairs = {}
    for path in timeseries_dir.glob("*.tif"):
        match = DATE_PAIR_PATTERN.fullmatch(path.stem)
        if match:
            pairs[path] = (match["reference"], match["secondary"])
    if not pairs:
        raise DolphinOutputError(
            f"No displacement rasters (<date>_<date>.tif) in {timeseries_dir}."
        )

    # TODO: dolphin's extra_reference_date creates a second reference date.
    # Supporting it needs the two parts of the time series to be chained.
    reference_dates = sorted({reference for reference, _ in pairs.values()})
    if len(reference_dates) > 1:
        raise DolphinOutputError(
            f"The displacement rasters in {timeseries_dir} use several reference "
            f"dates {reference_dates}. Only one reference date is supported."
        )

    displacement_files = {
        parse_date(secondary): path for path, (_, secondary) in pairs.items()
    }
    return parse_date(reference_dates[0]), dict(sorted(displacement_files.items()))


def find_ministack_product(
    interferogram_dir: Path, prefix: str, combined_tag: str
) -> Path | None:
    """Find a phase linking product, combined over all ministacks.

    Parameters
    ----------
    interferogram_dir : Path
        Dolphin's ``interferograms`` directory.
    prefix : str
        File name prefix, for example ``temporal_coherence``.
    combined_tag : str
        Tag of the file combining several ministacks: ``average`` or ``full``.

    Returns
    -------
    Path or None
        ``<prefix>_<combined_tag>_<span>.tif`` if it exists, otherwise the only
        ``<prefix>_<span>.tif``. None if there is neither.

    Raises
    ------
    DolphinOutputError
        If there are several per-ministack files but no combined file, because
        then it is unclear which one to use.
    """
    combined = sorted(interferogram_dir.glob(f"{prefix}_{combined_tag}_*.tif"))
    if combined:
        return combined[-1]

    single_ministack = [
        path
        for path in sorted(interferogram_dir.glob(f"{prefix}_*.tif"))
        if DATE_PAIR_PATTERN.fullmatch(path.stem.removeprefix(f"{prefix}_"))
    ]
    if len(single_ministack) > 1:
        names = ", ".join(path.name for path in single_ministack)
        raise DolphinOutputError(
            f"Found several {prefix} rasters but no combined "
            f"{prefix}_{combined_tag}_*.tif in {interferogram_dir}: {names}."
        )
    return single_ministack[0] if single_ministack else None


def find_crlb_files(interferogram_dir: Path) -> dict[datetime.date, Path]:
    """Find the per-date CRLB rasters ``crlb_<date>.tif``.

    Parameters
    ----------
    interferogram_dir : Path
        Dolphin's ``interferograms`` directory.

    Returns
    -------
    dict[datetime.date, Path]
        One raster per date, sorted by date. Empty if CRLB was not written.
    """
    crlb_files = {}
    for path in interferogram_dir.glob("crlb_*.tif"):
        match = CRLB_PATTERN.fullmatch(path.stem)
        if match:
            crlb_files[parse_date(match["date"])] = path
    return dict(sorted(crlb_files.items()))


def find_geometry_dir(dolphin_dir: Path) -> Path | None:
    """Find the directory with the stitched static layers.

    The compass_dolphin_claude pipeline writes it inside dolphin's work
    directory. sweets writes it next to it.

    Parameters
    ----------
    dolphin_dir : Path
        Dolphin's work directory.

    Returns
    -------
    Path or None
        The first existing candidate, or None.
    """
    for candidate in (
        dolphin_dir / GEOMETRY_DIRECTORY,
        dolphin_dir.parent / GEOMETRY_DIRECTORY,
    ):
        if candidate.is_dir():
            return candidate
    return None


def _existing_file(path: Path) -> Path | None:
    """Return the path if the file exists, otherwise None."""
    return path if path.is_file() else None


def find_dolphin_outputs(
    dolphin_dir: Path, geometry_dir: Path | None = None
) -> DolphinOutputs:
    """Find all rasters of a dolphin run that the point export can use.

    Parameters
    ----------
    dolphin_dir : Path
        Dolphin's work directory.
    geometry_dir : Path, optional
        Directory with the stitched static layers. By default it is searched
        inside and next to ``dolphin_dir``.

    Returns
    -------
    DolphinOutputs
        The rasters found. Missing optional rasters are None, with a warning.

    Raises
    ------
    DolphinOutputError
        If the displacement rasters or ``velocity.tif`` are missing, or the
        ministack products are ambiguous.
    """
    timeseries_dir = dolphin_dir / TIMESERIES_DIRECTORY
    interferogram_dir = dolphin_dir / INTERFEROGRAM_DIRECTORY
    if not timeseries_dir.is_dir():
        raise DolphinOutputError(
            f"{timeseries_dir} does not exist. Is {dolphin_dir} dolphin's "
            "work directory, and did dolphin finish?"
        )

    reference_date, displacement_files = find_displacement_files(timeseries_dir)
    velocity = timeseries_dir / "velocity.tif"
    if not velocity.is_file():
        raise DolphinOutputError(f"{velocity} does not exist.")

    if geometry_dir is None:
        geometry_dir = find_geometry_dir(dolphin_dir)
    if geometry_dir is None:
        logger.warning("No geometry directory found. Leaving out geometry attributes.")
        geometry_dir = dolphin_dir / GEOMETRY_DIRECTORY  # makes every file "missing"

    outputs = DolphinOutputs(
        reference_date=reference_date,
        displacement_files=displacement_files,
        velocity=velocity,
        temporal_coherence=find_ministack_product(interferogram_dir, *TEMPORAL_COHERENCE),
        similarity=find_ministack_product(interferogram_dir, *SIMILARITY),
        shp_counts=find_ministack_product(interferogram_dir, *SHP_COUNTS),
        ps_mask=_existing_file(interferogram_dir / "ps_mask_looked.tif"),
        amplitude_dispersion=_existing_file(
            interferogram_dir / "amp_dispersion_looked.tif"
        ),
        inversion_residuals=_existing_file(
            timeseries_dir / "unw_inversion_residuals.tif"
        ),
        connected_components=_existing_file(
            timeseries_dir / "conncomp_intersection.tif"
        ),
        crlb_files=find_crlb_files(interferogram_dir),
        height=_existing_file(geometry_dir / "height.tif"),
        local_incidence_angle=_existing_file(
            geometry_dir / "local_incidence_angle.tif"
        ),
        los_east=_existing_file(geometry_dir / "los_east.tif"),
        los_north=_existing_file(geometry_dir / "los_north.tif"),
        layover_shadow_mask=_existing_file(geometry_dir / "layover_shadow_mask.tif"),
    )
    logger.info(
        "Found %d dates from %s to %s in %s.",
        len(outputs.dates),
        outputs.dates[0],
        outputs.dates[-1],
        dolphin_dir,
    )
    return outputs
