#!/bin/bash
# Regrid a weather source onto HEALPix and publish it to EnergyBench through the LSDF.
# SOURCES may name several, which are then regridded one after the other.
#
# Publishes on the LSDF route: the repository is written straight into the bucket on the
# LSDF (lsdf.dst_dir_data), and the STAC records are handed over through the inbox
# (lsdf.dst_dir_inbox), which the VM publishes from every ten minutes. Only the years in
# YEARS are regridded (s. --years); the run's outputs and logs go to its run directory
# WORK.
#
# Usage, from the crawler checkout on a login node:
#   RELEASE=v0.1.0 SOURCES=barra2_r2 bash scripts/weather/healpix_process_lsdf.sbatch
# RELEASE (v<major>.<minor>.<patch>, v0.1.0 for the first full run) and SOURCES are
# required. Run with bash, it creates logs/ and submits itself with its Slurm log there
# (Slurm won't create the folder); the crawler's own detailed log is in $WORK/logs/.
# Override any setting below the same way, and Slurm's own flags override the #SBATCH
# ones, which is how a heavier source gets more room:
#   RELEASE=v0.1.0 SOURCES=icon_dream_global YEARS="2010 2011" WORKERS=17 \
#       TIME_LIMIT=48:00:00 bash scripts/weather/healpix_process_lsdf.sbatch
#
# DRY_RUN and EXTRA_OPTS test the setup before the real run. DRY_RUN=yes resolves the
# tasks and the weights and writes nothing; EXTRA_OPTS passes further "-o key=value"
# overrides, which caps a test run at a lower and cheaper level:
#   DRY_RUN=yes RELEASE=v0.0.1 SOURCES=barra2_r2 MONTHS=01 \
#       bash scripts/weather/healpix_process_lsdf.sbatch
#   RELEASE=v0.0.1 SOURCES=barra2_r2 MONTHS=01 PUBLISH=no \
#       EXTRA_OPTS="healpix_max_level.barra2_r2=6" \
#       bash scripts/weather/healpix_process_lsdf.sbatch

#SBATCH --job-name=healpix-lsdf
#SBATCH --partition=cpu          # e.g. cpu, batch -- see `sinfo`
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=26       # GRIB decode and the regrid each use ~1.5 cores per worker
#SBATCH --mem=500000mb           # ~20 GB peak per worker at block_memory_mb=8192
#SBATCH --time=24:00:00          # adjust to how many (year, month, variable) tasks you run
#SBATCH --signal=B:USR1@600      # SIGUSR1 to this shell 10 min before the limit

set -euo pipefail

: "${RELEASE:?set RELEASE, e.g. RELEASE=v0.1.0 for the first full run}"
: "${SOURCES:?set SOURCES, e.g. SOURCES=barra2_r2 (see --sources for the full list)}"

YEARS="${YEARS:-2010}"
MONTHS="${MONTHS:-}"                  # empty regrids every month of YEARS
VARIABLES="${VARIABLES:-}"            # empty regrids every variable in the raw files
WORKERS="${WORKERS:-12}"
BLOCK_MEMORY_MB="${BLOCK_MEMORY_MB:-8192}"
PUBLISH="${PUBLISH:-yes}"             # PUBLISH=no keeps the repository and STAC in $WORK
DRY_RUN="${DRY_RUN:-no}"              # DRY_RUN=yes writes nothing, see below
TIME_LIMIT="${TIME_LIMIT:-24:00:00}"  # keep in sync with --time above
CONDA_ENV="${CONDA_ENV:-healpix}"
# Further "-o key=value" overrides, space separated and without commas (Slurm's --export
# splits on those). They are passed last, so they win over the ones set below.
EXTRA_OPTS="${EXTRA_OPTS:-}"

# Not yet in a job: make the log folder, then submit this script with its log there.
if [ -z "${SLURM_JOB_ID:-}" ]; then
    mkdir -p logs
    exec sbatch --output=logs/%x-%j.out --time="$TIME_LIMIT" "$0" "$@"
fi

LSDF="${LSDF:-/lsdf/kit/scc/projects/renewbench}"
RAW="${RAW:-$LSDF/raw/weather}"
RESOURCES="${RESOURCES:-$LSDF/regrid_resources}"
ENERGYBENCH="${ENERGYBENCH:-$LSDF/energybench}"   # the VM's /mnt/lsdf-data
WORK="${WORK:-$LSDF/work/weather/run-$RELEASE}"   # run directory, outputs and logs
CRAWLER="${CRAWLER:-${SLURM_SUBMIT_DIR:-$PWD}}"

# Group-writable, so the VM can read the data and move the release out of the inbox.
umask 0002

# What to do when Slurm announces the time limit: hand over to a fresh job with the same
# arguments, which the checkpoint makes skip whatever this one finished. The successor is
# submitted as this job gives up, never beside it -- one writer per repository. The month
# in flight is lost with the session and regridded again, because a key is recorded only
# once its month is committed.
timeout_handler() {
    echo "== approaching the Slurm time limit, handing over to a fresh job"
    sbatch --job-name="${SLURM_JOB_NAME:-healpix-lsdf}" \
           --output=logs/%x-%j.out \
           --time="$TIME_LIMIT" \
           --export=ALL,RELEASE="$RELEASE",SOURCES="$SOURCES",YEARS="$YEARS",MONTHS="$MONTHS",VARIABLES="$VARIABLES",WORKERS="$WORKERS",BLOCK_MEMORY_MB="$BLOCK_MEMORY_MB",PUBLISH="$PUBLISH",DRY_RUN="$DRY_RUN",EXTRA_OPTS="$EXTRA_OPTS",TIME_LIMIT="$TIME_LIMIT",CONDA_ENV="$CONDA_ENV" \
           "$0"
    exit 0
}
trap 'timeout_handler' USR1

echo "== processing release $RELEASE for: $SOURCES, years $YEARS"
cd "$CRAWLER"
module purge
# NOTE: replace with your own environment manager/name
export MAMBA_ROOT_PREFIX="$HOME/micromamba"
eval "$("$HOME/.local/bin/micromamba" shell hook -s bash)"
micromamba activate "$CONDA_ENV"
echo "== environment '$CONDA_ENV' activated"

PUBLISH_FLAG=""
[ "$PUBLISH" = "yes" ] || PUBLISH_FLAG="--no-publish"
DRY_RUN_FLAG=""
[ "$DRY_RUN" = "no" ] || DRY_RUN_FLAG="--dry-run"

# One "-o" per override: the flag takes a single value and is repeated. Unquoted on
# purpose, EXTRA_OPTS is a list of arguments and not one.
# shellcheck disable=SC2086
EXTRA_ARGS=()
for opt in $EXTRA_OPTS; do EXTRA_ARGS+=(-o "$opt"); done

# SOURCES/YEARS/MONTHS/VARIABLES stay unquoted on purpose: each is a list of arguments,
# not one. The trailing & keeps this shell alive to catch the timeout signal.
# shellcheck disable=SC2086
python -m scripts.weather.healpix_process \
    --release "$RELEASE" \
    --sources $SOURCES \
    --years $YEARS \
    ${MONTHS:+--months $MONTHS} \
    ${VARIABLES:+--variables $VARIABLES} \
    --workers "$WORKERS" \
    $PUBLISH_FLAG \
    $DRY_RUN_FLAG \
    -o block_memory_mb="$BLOCK_MEMORY_MB" \
    -o paths.dst_dir_raw="$RAW" \
    -o paths.dst_dir_proc="$WORK" \
    -o paths.resources_dir="$RESOURCES" \
    -o route=lsdf \
    -o lsdf.dst_dir_data="$ENERGYBENCH/data" \
    -o lsdf.dst_dir_inbox="$ENERGYBENCH/inbox" \
    ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"} &
PYTHON_PID=$!
wait $PYTHON_PID

if [ "$DRY_RUN" != "no" ]; then
    echo "== dry run; nothing was written"
elif [ "$PUBLISH" = "yes" ]; then
    echo "== handed over; the VM publishes it within ten minutes:"
    ls -la "$ENERGYBENCH/inbox"
else
    echo "== not published; the release stays in $WORK"
fi
