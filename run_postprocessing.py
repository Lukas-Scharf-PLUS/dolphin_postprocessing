#!/usr/bin/env python
"""Command-line entry point: export a dolphin run to one GeoParquet point file.

Usage:
  python run_postprocessing.py --dolphin-dir <dolphin work directory>
  python run_postprocessing.py --dolphin-dir <dir> --exclude displacement_std
"""

import argparse
import logging
import sys
from pathlib import Path

from postprocessing.attributes import FIXED_ATTRIBUTES, GROUPS
from postprocessing.dolphin_outputs import DolphinOutputError, find_dolphin_outputs
from postprocessing.export import DEFAULT_BLOCK_SIZE, ExportError, export_points

logger = logging.getLogger("postprocessing")

# Sentinel-1 C-band, the same value dolphin uses.
SENTINEL1_WAVELENGTH_M = 0.055465764662349676
DEFAULT_OUTPUT_NAME = "dolphin_points.parquet"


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
    parser.add_argument(
        "--output", type=Path,
        help=f"Output file. Default: <dolphin-dir>/{DEFAULT_OUTPUT_NAME}.",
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
    output_file = (args.output or dolphin_dir / DEFAULT_OUTPUT_NAME).expanduser().resolve()

    # Expected problems get a clear message instead of a long stack trace.
    try:
        outputs = find_dolphin_outputs(dolphin_dir, geometry_dir)
        export_points(
            outputs,
            output_file,
            wavelength_m=args.wavelength,
            excluded=args.exclude,
            block_size=args.block_size,
            overwrite=args.overwrite,
        )
    except (DolphinOutputError, ExportError, ValueError) as error:
        logger.error("%s", error)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
