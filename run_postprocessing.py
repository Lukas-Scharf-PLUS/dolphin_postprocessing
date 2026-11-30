#!/usr/bin/env python
"""Command-line entry point: export a dolphin run to one GeoParquet point file.

The file is named after its content, e.g.
S1_ASC_073_IW1-IW2_VV_20200105_20251229_vienna.parquet, and contains the
processing metadata (also written next to it as <name>.metadata.json).

Usage:
  python run_postprocessing.py --dolphin-dir <dolphin work directory> --area-name vienna
  python run_postprocessing.py --dolphin-dir <dir> --output-dir <folder>
  python run_postprocessing.py --dolphin-dir <dir> --output <file.parquet>
  python run_postprocessing.py --dolphin-dir <dir> --exclude displacement_crlb
"""

import argparse
import json
import logging
import sys
from pathlib import Path

from postprocessing.attributes import FIXED_ATTRIBUTES, GROUPS
from postprocessing.dolphin_outputs import DolphinOutputError, find_dolphin_outputs
from postprocessing.export import DEFAULT_BLOCK_SIZE, ExportError, export_points
from postprocessing.metadata import (
    METADATA_KEY,
    build_output_name,
    clean_area_name,
    collect_metadata,
    write_sidecar,
)

logger = logging.getLogger("postprocessing")

# Sentinel-1 C-band, the same value dolphin uses.
SENTINEL1_WAVELENGTH_M = 0.055465764662349676


def create_parser() -> argparse.ArgumentParser:
    """Create the command-line parser.

    Returns
    -------
    argparse.ArgumentParser
        The configured parser.
    """
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--dolphin-dir", type=Path, required=True,
        help="Dolphin's work directory (contains timeseries/ and interferograms/).",
    )
    parser.add_argument(
        "--geometry-dir", type=Path,
        help="Stitched static layers. Default: searched in and next to --dolphin-dir.",
    )
    output = parser.add_mutually_exclusive_group()
    output.add_argument(
        "--output-dir", type=Path,
        help="Folder for the output file, which is named after its content. "
        "Default: --dolphin-dir.",
    )
    output.add_argument(
        "--output", type=Path,
        help="Output file, to choose the name yourself instead.",
    )
    parser.add_argument(
        "--area-name",
        help="Name of the area, e.g. vienna. Added to the file name and metadata.",
    )
    parser.add_argument(
        "--exclude", nargs="+", default=[], metavar="NAME",
        help=f"Groups or columns to leave out. Groups: {', '.join(GROUPS)}. "
        f"Columns: {', '.join(a.name for a in FIXED_ATTRIBUTES)}.",
    )
    parser.add_argument(
        "--wavelength", type=float, default=SENTINEL1_WAVELENGTH_M,
        help="Radar wavelength in meters (default: Sentinel-1).",
    )
    parser.add_argument(
        "--block-size", type=int, default=DEFAULT_BLOCK_SIZE,
        help="Raster rows and columns processed at a time.",
    )
    parser.add_argument(
        "--overwrite", action="store_true", help="Replace the output file if it exists."
    )
    return parser


def main() -> int:
    """Parse the command line and write the point file.

    Returns
    -------
    int
        Process exit code: 0 on success, 1 if the export failed.
    """
    args = create_parser().parse_args()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s"
    )
    dolphin_dir = args.dolphin_dir.expanduser().resolve()
    geometry_dir = args.geometry_dir.expanduser().resolve() if args.geometry_dir else None

    # An empty name (e.g. an empty Argo parameter) means no area name.
    area_name = args.area_name or None

    # Expected problems get a clear message instead of a long stack trace.
    try:
        if area_name is not None:
            clean_area_name(area_name)  # fail before the slow export
        outputs = find_dolphin_outputs(dolphin_dir, geometry_dir)
        metadata = collect_metadata(
            outputs, dolphin_dir, area_name=area_name,
            wavelength_m=args.wavelength, excluded=args.exclude,
        )
        output_file = _output_file(args, dolphin_dir, metadata)
        export_points(
            outputs,
            output_file,
            wavelength_m=args.wavelength,
            excluded=args.exclude,
            block_size=args.block_size,
            overwrite=args.overwrite,
            file_metadata={METADATA_KEY: json.dumps(metadata, default=str)},
        )
        logger.info("Wrote the metadata also to %s", write_sidecar(metadata, output_file))
    except (DolphinOutputError, ExportError, ValueError) as error:
        logger.error("%s", error)
        return 1
    return 0


def _output_file(args: argparse.Namespace, dolphin_dir: Path, metadata: dict) -> Path:
    """Return the output file: --output, or a name built from the metadata.

    Parameters
    ----------
    args : argparse.Namespace
        The parsed command line.
    dolphin_dir : Path
        Dolphin's work directory, the default output folder.
    metadata : dict
        From ``collect_metadata``.

    Returns
    -------
    Path
        Absolute path of the ``.parquet`` file.
    """
    if args.output:
        return args.output.expanduser().resolve()
    output_dir = (args.output_dir or dolphin_dir).expanduser().resolve()
    return output_dir / build_output_name(metadata)


if __name__ == "__main__":
    sys.exit(main())
