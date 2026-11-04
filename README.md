# dolphin post-processing: one point file per run

Turns the raster output of a [dolphin](https://github.com/isce-framework/dolphin)
run into **one GeoParquet file**, with one point per valid pixel. Each point holds:

- position, geometry and quality attributes,
- the displacement time series (`D<YYYYMMDD>` columns, in mm),
- time-series model parameters computed **as defined by EGMS** (European Ground
  Motion Service): mean velocity, acceleration and seasonal amplitude, each with
  a standard deviation, plus the RMSE and the day of the year of the seasonal peak.

It works for dolphin runs from the
[compass_dolphin_claude](../compass_dolphin_claude) pipeline and from sweets.

## Setup

```bash
mamba env create -f environment.yaml
mamba activate dolphin-postprocessing
```

This is a separate environment from `compass-dolphin` on purpose. COMPASS forces
numpy 1.x there, which limits rasterio to 1.4 and pyarrow to 21 or older.
rasterio 1.4 cannot read Float16 GeoTIFFs, and dolphin writes temporal coherence,
CRLB and correlation rasters as Float16.

## How to run

```bash
python run_postprocessing.py --dolphin-dir ~/projects/ADUCAT/data/COMPASS-dolphin-test/ASC_073/dolphin
```

This writes `<dolphin-dir>/dolphin_points.parquet`. Options:

| Option | Meaning |
| --- | --- |
| `--dolphin-dir` | dolphin's work directory (contains `timeseries/`, `interferograms/`) |
| `--geometry-dir` | Stitched static layers. Default: `<dolphin-dir>/geometry`, else `geometry/` next to it (sweets layout) |
| `--output` | Output file |
| `--exclude NAME ...` | Groups or columns to leave out (see below) |
| `--wavelength` | Radar wavelength in m, default Sentinel-1 |
| `--block-size` | Raster rows/columns read at a time (default 512). Smaller uses less memory |
| `--overwrite` | Replace an existing output file |

Example without the per-date standard deviations and the PS columns:

```bash
python run_postprocessing.py --dolphin-dir <dir> --exclude displacement_std persistent_scatterers
```

Read the result in Python with `geopandas.read_parquet(path)`, or open it in QGIS.

## Run with Docker

The image contains the conda environment and the code. Its entry point is
`run_postprocessing.py`, so options go straight after the image name. It is
published to the GitHub Container Registry by
`.github/workflows/docker.yml` (see below), or you can build it yourself:

```bash
docker build -t dolphin-postprocessing .
```

The container only sees folders you mount into it with `-v host_path:container_path`.
Mount the folder that **contains** the dolphin directory, so a `geometry/` folder
next to it (sweets layout) is found too:

```bash
docker run --rm \
  --user "$(id -u):$(id -g)" \
  -v ~/projects/ADUCAT/data/COMPASS-dolphin-test/ASC_073:/data \
  ghcr.io/lukas-scharf-plus/dolphin_postprocessing:latest \
  --dolphin-dir /data/dolphin
```

`--user` runs the container as you, so the output file belongs to you and the
container may write into your folder. Replace the image name with
`dolphin-postprocessing` to use a locally built image.

Run the tests inside the image:

```bash
docker run --rm --entrypoint /usr/local/bin/_entrypoint.sh \
  dolphin-postprocessing python -m pytest /app/tests
```

### Publishing the image

On every push to `main`, GitHub Actions builds the image, runs the tests in it,
and pushes it to `ghcr.io/lukas-scharf-plus/dolphin_postprocessing` with the tags `latest`
and `sha-<commit>`. Pushing a git tag like `v1.0.0` also publishes `1.0.0` and
`1.0`. Pull requests are built and tested but not published. No secrets need to
be set up: the workflow uses the repository's built-in `GITHUB_TOKEN`.

The image is linked to this repository and is public like it, so anyone (including
Argo or Kubernetes) can pull it without logging in. Its visibility can be changed
under your GitHub profile → Packages → Package settings.

For reproducible runs (e.g. in Argo), use the `sha-<commit>` or version tag
instead of `latest`: `latest` changes on every push, and cluster nodes may cache
an older one.

## How to run the tests

```bash
python -m pytest tests
```

The tests write small synthetic rasters and need no real data.

## Output columns

Every column stores its unit and description in the Parquet file. `point_id` and
the point geometry (pixel center, in the CRS of dolphin's output) are always written.

| Group (`--exclude`) | Columns | Source |
| --- | --- | --- |
| `position` | `point_id`, `row`, `col`, `lon`, `lat` | computed |
| `geometry` | `height`, `local_incidence_angle`, `los_east`, `los_north`, `los_up` | `geometry/*.tif` (`los_up` computed) |
| `phase_linking` | `temporal_coherence`, `similarity`, `shp_count` | `interferograms/` (see "ministacks" below) |
| `persistent_scatterers` | `is_ps`, `amp_dispersion` | `interferograms/ps_mask_looked.tif`, `amp_dispersion_looked.tif` |
| `quality_flags` | `inversion_residual`, `conncomp_ok`, `layover_shadow` | `timeseries/unw_inversion_residuals.tif`, `conncomp_intersection.tif`, `geometry/layover_shadow_mask.tif` |
| `dolphin_velocity` | `velocity_dolphin` (mm/year) | `timeseries/velocity.tif` |
| `model` | `mean_velocity`, `mean_velocity_std`, `acceleration`, `acceleration_std`, `seasonality`, `seasonality_std`, `season_peak_doy`, `season_peak_doy_std`, `rmse` | fitted, see below |
| `model_coherence` | `model_temporal_coherence` | fitted, see below |
| `displacement` | `D<YYYYMMDD>` (mm, positive toward the satellite) | `timeseries/<ref>_<date>.tif` |
| `displacement_std` | `D<YYYYMMDD>_std` (mm) | `interferograms/crlb_<date>.tif` |

You can also exclude single columns by name, for example `--exclude similarity`.

Notes on some columns:

- **`is_ps`** is 1 if at least one full-resolution PS pixel lies inside the output
  pixel. With strides of 2 × 1, an output pixel covers two full-resolution pixels.
- **`velocity_dolphin`** is a plain linear fit that leaves out the reference date.
  `mean_velocity` includes it (the value is 0 there) and has seasonal terms, so the
  two differ slightly.
- **`D<date>_std`** comes from dolphin's Cramér-Rao lower bound (CRLB) of the
  phase: the phase linking uncertainty only. Unwrapping and atmospheric errors are
  not included. These columns made up 13–20% of the file in the test runs.
- **`height`** is in the DEM's vertical reference. In the compass_dolphin_claude
  pipeline, that is the WGS84 ellipsoid.

## How it works

1. **Find the files** (`postprocessing/dolphin_outputs.py`). Only the displacement
   rasters and `velocity.tif` are required. Each other raster is optional: if it
   is missing or lies on a different grid, its columns are left out with a warning.
2. **Ministacks.** With one ministack, dolphin writes `temporal_coherence_<span>.tif`.
   With several, it writes one file per ministack plus
   `temporal_coherence_average_<span>.tif` (and `shp_counts_average_`,
   `similarity_full_`). The combined file is used if it exists, otherwise the only
   file. Several per-ministack files without a combined file are an error.
3. **Block loop** (`postprocessing/export.py`). The rasters are read in blocks.
   Every pixel with a valid velocity becomes a point. The time-series model is
   fitted in the same loop, so the time series are read only once.
4. **Writing.** The file is written to `<output>.partial` and renamed only after
   success, so a crash never leaves a file that looks complete.

### Time-series model (`postprocessing/timeseries_model.py`)

The definitions follow the EGMS *Product Description and Format Specification*
(sections 5.1 and 11.4).

#### The idea in short

A displacement time series is a list of numbers, one per date. To compare points,
or to compare with EGMS, we describe each series with a few numbers:

- How fast does the point move on average? This is the **velocity**.
- Is the motion speeding up or slowing down? This is the **acceleration**.
- Does the point move back and forth every year, for example because buildings
  expand in summer? This is the **seasonal amplitude**, plus the time of year of
  the peak.
- How much of the series do these numbers *not* explain? This is the **RMSE**.

Each number comes from fitting a smooth curve (a "model") to the series with least
squares, which means choosing the curve that minimizes the sum of squared
differences to the data. Every number also gets a **standard deviation**, which
says how precisely the data determine it.

#### Time variables

For acquisition $i$ (date $D_i$, first date $D_0$):

$$
t_i = \frac{D_i - D_0}{365.25\ \text{days}} \qquad\text{(years since the first date, used for the polynomial)}
$$

$$
\tau_i = \frac{D_i - \text{2000-01-01}}{365.25\ \text{days}} \qquad\text{(calendar time, used for the seasonal term)}
$$

Both are "time in years", only measured from different starting points:

- $t$ starts at **the first acquisition of the run**. With this choice, $a_0$ is
  the displacement at the first date. It also keeps the numbers small, which
  keeps the $t^2$ and $t^3$ terms numerically well behaved.
- $\tau$ starts at **a fixed calendar date** (1 January 2000). Only the fraction
  after the decimal point matters for $\cos(2\pi\tau)$ and $\sin(2\pi\tau)$, and
  that fraction is how far into the calendar year the date lies (0.0 = 1 January,
  0.5 ≈ 1 July). So the seasonal peak is a real day of the year that you can
  compare between runs. If $t$ were used here, "peak at 0.3" would mean 0.3
  years after whichever date the run happened to start.

Example: a run starts on 2021-03-15. For the acquisition on 2022-07-01,
$t = 473 / 365.25 = 1.295$ (1.3 years into the run) and
$\tau = 8217 / 365.25 = 22.497$ (22 years after 2000, about halfway through the year).

The seasonal term is an annual oscillation:

$$
S(\tau) = c\,\cos(2\pi\tau) + s\,\sin(2\pi\tau) = A\,\cos\!\big(2\pi(\tau - \tau_\text{peak})\big),
\qquad A = \sqrt{c^2 + s^2},\quad \tau_\text{peak} = \frac{\mathrm{atan2}(s, c)}{2\pi}
$$

The sine/cosine form keeps the model linear in its unknowns, so least squares
solves it directly. Amplitude and peak time follow from $c$ and $s$ afterwards.

#### The three models

EGMS fits **three separate models** to each series $d(t)$ (in mm). Each parameter
comes from the simplest model that contains it:

| Model | Formula | Gives |
| --- | --- | --- |
| 1: linear + seasonal | $d(t) = a_0 + v\,t + S(\tau)$ | `mean_velocity` $= v$ |
| 2: quadratic + seasonal | $d(t) = a_0 + v\,t + \tfrac{1}{2}\,\text{acc}\,t^2 + S(\tau)$ | `acceleration` $= \text{acc}$ |
| 3: cubic + seasonal | $d(t) = a_0 + a_1 t + \tfrac{1}{2}a_2 t^2 + \tfrac{1}{6}a_3 t^3 + S(\tau)$ | `seasonality` $= A$, `season_peak_doy`, `rmse` |

Why three models and not one?

- **Velocity** comes from model 1, without acceleration. It is then the best
  straight line through the whole period: the average rate. In model 2, $v$ would
  be the rate at the first date only.
- **Acceleration** needs at least a quadratic term, so it comes from model 2.
- **Seasonality and RMSE** come from the most flexible model 3. A slow non-linear
  trend that a straight line would miss is absorbed by the cubic, so it neither
  leaks into the seasonal amplitude nor inflates the RMSE.

EGMS writes the quadratic term as $a_2 x^2$ and reports $2a_2$. Writing it as
$\tfrac{1}{2}\,\text{acc}\,t^2$ gives the same number directly.

#### Least squares and standard deviations

Each model is written as $\mathbf{d} = G\,\mathbf{x} + \mathbf{r}$, where $G$ has
one row per date and one column per term ($1$, $t$, $t^2/2$, …, $\cos$, $\sin$).
The estimate and its unscaled covariance are:

$$
\hat{\mathbf{x}} = (G^\mathsf{T}G)^{-1}G^\mathsf{T}\mathbf{d}, \qquad Q = (G^\mathsf{T}G)^{-1},
\qquad \mathbf{r} = \mathbf{d} - G\hat{\mathbf{x}}
$$

$Q$ only depends on the dates. It is scaled with the noise level, estimated from
the residuals $r_i$ of the $n$ dates:

$$
s_r = \sqrt{\frac{1}{n-1}\sum_i (r_i - \bar r)^2}, \qquad
\text{rmse} = \sqrt{\frac{1}{n}\sum_i r_i^2}\ \ \text{(model 3)}
$$

| Column | Formula |
| --- | --- |
| `mean_velocity_std` | $\sigma_v = \sqrt{Q_{vv}}\; s_r$ (model 1) |
| `acceleration_std` | $\sigma_\text{acc} = \sqrt{Q_\text{acc,acc}}\; s_r$ (model 2) |
| `seasonality_std` | $\sigma_A = \sqrt{\tfrac{4-\pi}{2}}\;\sqrt{\tfrac{Q_{cc} + Q_{ss}}{2}}\;\text{rmse}$ (model 3) |
| `season_peak_doy` | $(\tau_\text{peak} \bmod 1) \cdot 365.25$ days (0 = 1 January) |
| `season_peak_doy_std` | $\dfrac{1}{2\pi}\,\dfrac{\sqrt{(Q_{cc} + Q_{ss})/2}\;\text{rmse}}{A} \cdot 365.25$ days |

What the formulas mean:

- **More dates and a longer period make $Q$ smaller**, so the parameters become
  more precise. Noisier data (larger $s_r$) makes them less precise.
- **The factor $\sqrt{(4-\pi)/2} \approx 0.66$** appears because an amplitude can
  never be negative. Even pure noise gives some $A > 0$, and such an amplitude
  follows a Rayleigh distribution rather than a normal one.
- **The peak day becomes meaningless when the amplitude is small**, because a
  tiny oscillation has no clear peak. Its standard deviation grows as $1/A$.
  EGMS reports no phase; `season_peak_doy` is an addition here.
- **These are formal standard deviations.** They assume independent noise on each
  date. Atmospheric effects are correlated in time, so the true uncertainty is
  usually larger. EGMS notes the same ("without considering the atmospheric phase
  screen").

#### Model temporal coherence

`model_temporal_coherence` turns the residuals of model 1 back into phase and
measures how consistent they are:

$$
\gamma_\text{model} = \left|\frac{1}{n}\sum_i \exp\!\left(j\,\frac{4\pi}{\lambda}\,r_i\right)\right|
$$

It is 1 when model 1 explains the series perfectly. It drops when the residuals
are large compared with the wavelength $\lambda$, either because the data are noisy
or because the point moves in a way the model does not describe, such as a sudden
step. dolphin's `temporal_coherence` uses no motion model: it checks whether one
phase per date explains all interferograms. So use `temporal_coherence` to judge
data quality, and `model_temporal_coherence` to judge whether model 1 fits.

#### Reading the values

- Signs: displacement is positive **toward the satellite**. A negative
  `mean_velocity` means moving away from the satellite, for example subsidence.
- A parameter is clearly present when it is larger than about two to three times
  its standard deviation, for example `abs(acceleration) > 3 * acceleration_std`.
- `season_peak_doy` around 200–250 (July to early September) with a clear
  amplitude is typical for thermal expansion of buildings.

Limits:

- With **less than one year** of data, the seasonal terms cannot be separated from
  the polynomial. All models are then fitted without them, and the seasonal
  columns are empty (a warning says so).
- A pixel needs at least one more valid date than the model has parameters
  (5, 6 and 7 dates). Otherwise its model columns are empty.
- Pixels without gaps share one design matrix and are solved together with one
  matrix product. Pixels with gaps are solved separately, still vectorized.

## Project structure

- `run_postprocessing.py`: command-line entry point.
- `postprocessing/dolphin_outputs.py`: finds dolphin's rasters.
- `postprocessing/attributes.py`: column names, groups, units and `--exclude`.
- `postprocessing/timeseries_model.py`: EGMS-style least-squares fits.
- `postprocessing/export.py`: block loop and GeoParquet writer.
- `tests/`: automated tests. `conftest.py` builds a small synthetic dolphin run.
- `environment.yaml`: conda environment definition.
- `Dockerfile`, `.dockerignore`: container image built from `environment.yaml`.
- `.github/workflows/docker.yml`: builds, tests and publishes the image to ghcr.io.
- `CLAUDE.md`: working instructions for Claude Code.
