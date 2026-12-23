"""Shared configuration for the precipitation forecast pipeline.

Every number here comes from SPEC.md. Nothing is duplicated elsewhere in the
code, so if SPEC.md changes there is exactly one place to change.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------- paths
DATA = ROOT / "data"
RAW = DATA / "raw"
INDIA_ECMWF = DATA / "india" / "ecmwf"
INDIA_NASA = DATA / "india" / "nasa"
LOGS = DATA / "logs"
DONE = LOGS / "done"
FAILURES = LOGS / "failures"

# ------------------------------------------------- forecast steps, SPEC 1.3
# Six steps give five daily totals: 24-48, 48-72, 72-96, 96-120, 120-144.
STEPS = (24, 48, 72, 96, 120, 144)
N_STEPS = len(STEPS)
N_DAYS = N_STEPS - 1

# ------------------------------------------------------ ECMWF open data, 2.1
MODEL = "aifs-ens"
STREAM = "enfo"
PARAM = "tp"
RUN_TIME = 0
TYPES = ("cf", "pf")

N_MEMBERS = 51
MEMBERS = tuple(range(N_MEMBERS))  # 0 is the control, 1-50 are perturbed

ARCHIVE_SOURCE = "google"
FALLBACK_SOURCE = "aws"
LIVE_SOURCE = "ecmwf"

MAX_RETRIES = 3
RETRY_AFTER = 30

# Expected GRIB keys, SPEC 2.5
EXPECT_SHORT_NAME = "tp"
EXPECT_UNITS = "kg m**-2"
EXPECT_STEP_TYPE = "accum"
EXPECT_GRID_TYPE = "regular_ll"

GLOBAL_NI = 1440
GLOBAL_NJ = 721
GRID_STEP = 0.25

# ------------------------------------------------------- India box, SPEC 1.4
LAT_MAX = 38.0
LAT_MIN = 6.0
LON_MIN = 68.0
LON_MAX = 98.0
N_LAT = 129
N_LON = 121

# Slices into the global field.
# ECMWF latitude DESCENDS from 90, longitude ASCENDS from 0 (SPEC 2.1),
# so the India rows run from latitude 38 down to latitude 6.
ROW_START = int(round((90.0 - LAT_MAX) / GRID_STEP))  # 208
ROW_STOP = ROW_START + N_LAT                          # 337, exclusive
COL_START = int(round(LON_MIN / GRID_STEP))           # 272
COL_STOP = COL_START + N_LON                          # 393, exclusive

# Coordinate axes of the saved India subset, in saved order.
INDIA_LATS = tuple(LAT_MAX - GRID_STEP * i for i in range(N_LAT))   # 38.0 -> 6.0
INDIA_LONS = tuple(LON_MIN + GRID_STEP * i for i in range(N_LON))   # 68.0 -> 98.0

# ---------------------------------------------------------- piles, SPEC 2.4
PILE_A_START = "20260513"  # first 00 UTC run on AIFS ENS v2

# ------------------------------------------- download plan, SPEC 2.6
MAX_CONNECTIONS = 8
REDUCED_CONNECTIONS = 4
DROP_AFTER_FILE_ERRORS = 3   # drop 8 -> 4 after this many file-level failures
RECOVER_AFTER_SECONDS = 900  # back to 8 after 15 quiet minutes, SPEC 2.6
DATES_IN_FLIGHT = 3          # keeps the 8-connection pool busy across dates
MIN_FREE_GB = 15             # SPEC 2.6, stop cleanly below this

# ----------------------------------------- negative differences, SPEC 3.6
# The tolerance is not a fixed number. It is derived from the packing quantum
# of the date being processed, because ECMWF dropped storage precision from
# 16 to 12 bits on 21 October 2026 (SPEC 2.1, measured) and a fixed -0.1 mm
# is finer than the new quantum. Differencing two values each quantised with
# step q can produce a spurious negative of up to about q, so twice q is a
# safe floor.
QUANTUM_TOLERANCE_FACTOR = 2.0

# Above this quantum a file is not trusted at all: rounding that coarse is too
# rough for the 1 mm threshold. Such a date fails; a live run stops.
MAX_TRUSTED_QUANTUM = 0.5


# ------------------------------------------------------- IMERG, SPEC 3.7
# Moved here from pipeline/nasa_process.py on 12 November 2026, once Pile A
# had finished and config.py was safe to touch again. nasa_process.py still
# carries the names, as aliases of these, so every caller and hand check
# reads the same numbers without being rewritten.

IMERG_PIXEL = 0.1                   # IMERG grid spacing, degrees
IMERG_N_PIX_LON = 3600
IMERG_N_PIX_LAT = 1800
IMERG_FILL_VALUE = -9999.9          # IMERG precipitation _FillValue
IMERG_FILL_TOLERANCE = 0.01         # the value is stored as float32
IMERG_COMPLETE_CNT = 48             # all 48 half-hourly fields contributed
IMERG_MIN_COMPLETE_FRACTION = 0.90  # SPEC 3.4; exactly 0.90 passes
IMERG_FRACTION_EPSILON = 1e-12      # guards the >= 0.90 test against float dust
IMERG_COORD_TOLERANCE = 1e-4        # lon is stored as float32
IMERG_AREA_TOLERANCE = 1e-9         # relative, for the weights-sum-to-area check

IMERG_REQUIRED_FILE_VERSION = "V07C"
IMERG_REQUIRED_DOI = "10.5067/GPM/IMERGDL/DAY/07"
IMERG_TITLE_MUST_CONTAIN = ("Late", "1 day", "0.1 degree")
IMERG_EXPECT_UNITS = "mm/day"

N_LEAD_DAYS = N_DAYS                # 6 steps give 5 daily totals

# -------------------------------------------------- publishing, SPEC 8.12
# Moved here from pipeline/publish.py on 12 November 2026, for the same
# reason and in the same way: publish.py keeps the names as aliases.

KEEP_RUNS = 8                       # SPEC 8.7, the Blob store
MANIFEST_MAX_AGE = 60               # SPEC 8.4, the documented minimum
RUN_FILE_MAX_AGE = 2_592_000        # SPEC 8.4, one month
TILE_DEGREES = 4.0                  # SPEC 8.4
NOT_INDIA = 255                     # SPEC 8.4
MEMBER_STEP = 0.0625                # SPEC 8.4, mm per stored integer
MEMBER_MAX_CODE = 65_535            # what an unsigned 16-bit value holds
STEPS_PER_MM = 16                   # 1 mm / MEMBER_STEP, exactly

MANIFEST_NAME = "manifest.json"     # the one blob that is ever rewritten
MARKERS_PREFIX = "published/"       # SPEC 8.5, one immutable marker a run
RUNS_PREFIX = "runs/"
PUBLISH_DIR = DATA / "publish"

# ------------------------------------------- GitHub Pages, SPEC 8.15 to 8.21
# Added 23 December 2026, when the forecast files moved off the Vercel Blob
# store and onto GitHub Pages. Nothing above this block changed: BlobStore
# still reads the same numbers, so switching back is one setting.

STORE_CONFIG = ROOT / "config" / "store.json"   # SPEC 11.5, the one address
SITE_DIR = ROOT / "site"            # SPEC 8.16, the deploy staging folder

KEEP_RUNS_PAGES = 3                 # SPEC 8.18. Every deploy replaces the
                                    # whole site, so the runs that are kept
                                    # are re-fetched and re-staged each time;
                                    # three is what that is worth paying for.

# SPEC 8.17. The published index, which is what "what is published" reads on
# Pages. There is no `list` API here, so the site carries its own listing.
INDEX_NAME = "published/index.json"

# SPEC 8.18. Carrying an old run forward means fetching its files from the
# live site. A fetch that fails is retried; a run that is still incomplete
# after that is dropped and logged, and never blocks the new run.
PAGES_FETCH_RETRIES = 3
PAGES_FETCH_BACKOFF = 2.0           # seconds, doubled each retry
PAGES_FETCH_TIMEOUT = 60

# SPEC 8.15. The fifteen count maps travel as one file, in a fixed order:
# threshold first, then lead day. offset = (k * n_days + day - 1) * map_bytes.
COUNTS_BUNDLE_NAME = "counts.u8"


def tolerance_for(coarsest_quantum: float) -> float:
    """The most negative daily difference tolerated for this date, in mm."""
    return -QUANTUM_TOLERANCE_FACTOR * coarsest_quantum


class GridLayoutError(ValueError):
    """The file's grid is not one we can cut India out of."""


def india_rows_for(first_lat: float) -> slice:
    """Rows covering India, given the file's own first latitude.

    ECMWF latitude descends, so row k holds latitude first_lat - 0.25 * k.
    """
    start = (first_lat - LAT_MAX) / GRID_STEP
    if abs(start - round(start)) > 1e-6:
        raise GridLayoutError(
            f"latitude {LAT_MAX} is not on the grid starting at {first_lat}"
        )
    start = int(round(start))
    stop = start + N_LAT
    if start < 0 or stop > GLOBAL_NJ:
        raise GridLayoutError(
            f"India rows {start}:{stop} fall outside the {GLOBAL_NJ}-row grid"
        )
    return slice(start, stop)


def india_cols_for(first_lon: float) -> slice:
    """Columns covering India, given the file's own first longitude.

    Column k holds longitude (first_lon + 0.25 * k) modulo 360. ECMWF used a
    first longitude of 0 on 13 May 2026 and 180 from 14 May 2026 onward, the
    only two conventions the archive contains (SPEC 2.1, measured over all
    177 dates), so this offset is computed per file and never assumed. India
    at 68-98 E is contiguous under both, which is checked rather than
    trusted.
    """
    start = ((LON_MIN - first_lon) % 360.0) / GRID_STEP
    if abs(start - round(start)) > 1e-6:
        raise GridLayoutError(
            f"longitude {LON_MIN} is not on the grid starting at {first_lon}"
        )
    start = int(round(start))
    stop = start + N_LON
    if stop > GLOBAL_NI:
        raise GridLayoutError(
            f"India columns {start}:{stop} wrap past the end of the "
            f"{GLOBAL_NI}-column grid, which this code does not handle"
        )
    return slice(start, stop)


def india_slice(first_lat: float = 90.0, first_lon: float = 0.0):
    """Return the (rows, cols) slice pair that cuts a global field to India."""
    return india_rows_for(first_lat), india_cols_for(first_lon)


def raw_dir(date: str) -> Path:
    """Folder holding one date's raw GRIB files."""
    return RAW / date


def raw_path(date: str, typ: str, step: int) -> Path:
    return raw_dir(date) / f"{typ}_{step:03d}.grib2"


def india_path(date: str) -> Path:
    return INDIA_ECMWF / f"{date}.npz"


def part_path(date: str) -> Path:
    return INDIA_ECMWF / f"{date}.npz.part"


def done_path(date: str) -> Path:
    return DONE / f"{date}.json"


def failure_path(date: str) -> Path:
    return FAILURES / f"{date}.json"


def ensure_dirs() -> None:
    for d in (RAW, INDIA_ECMWF, INDIA_NASA, DONE, FAILURES):
        d.mkdir(parents=True, exist_ok=True)
