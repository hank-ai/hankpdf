#!/usr/bin/env bash
# Local copy of the hosted CI pipeline (.github/workflows/ci.yml), step for step.
#
# Jobs of ci.yml and where each runs here:
#   lint                     uv sync, ruff check, ruff format, mypy
#   workflow-audit           zizmor 1.24.1, actionlint
#   versions-single-source   one grep for the pinned commit
#   test (macos-latest)      pytest tests/unit -v, on this machine
#   test (ubuntu-latest)     the same in a Linux container (needs Docker)
#   test (windows-latest)    NOT run here. Only hosted CI can run it.
# Extra, not in hosted CI:
#   two additional ruff steps check the measurement and fixture tools;
#   one step runs tests/integration.
#
# Usage:
#   bash scripts/local-ci.sh [--lint-only] [--no-linux] [--no-integration]
#
# --lint-only runs the lint, workflow-audit and versions jobs and stops (a
# fast check before a push). The other two options leave one test step out.
#
# The script stops at the first step that fails. It prints one PASS or FAIL
# line for each step and keeps the full output of each step in the log
# directory (LOCAL_CI_LOG_DIR, default .local-ci/). The exit code is 0 only
# when every step passed.
#
# Memory: the test steps run through scripts/run_capped.py with a ceiling of
# LOCAL_CI_MAX_GB (default 10). Run nothing else heavy at the same time.
# The Linux step tests the committed tree (git archive HEAD), not the
# working tree. The memory of the Docker VM is its ceiling.

set -uo pipefail
cd "$(dirname "$0")/.." || exit 2

run_linux=1
run_integration=1
lint_only=0
for arg in "$@"; do
    case "$arg" in
        --lint-only) lint_only=1 ;;
        --no-linux) run_linux=0 ;;
        --no-integration) run_integration=0 ;;
        *) echo "usage: bash scripts/local-ci.sh [--lint-only] [--no-linux] [--no-integration]" >&2; exit 2 ;;
    esac
done

log_dir=${LOCAL_CI_LOG_DIR:-.local-ci}
max_gb=${LOCAL_CI_MAX_GB:-10}
mkdir -p "$log_dir"
n=0

# step <name> <command...>: run one step, print PASS or FAIL, stop on FAIL.
step() {
    local name=$1
    shift
    n=$((n + 1))
    local log
    log="$log_dir/$(printf '%02d' "$n")-$name.log"
    "$@" > "$log" 2>&1
    local rc=$?
    local summary
    summary=$(grep -E 'passed|failed|error|All checks passed|already formatted|Success:|No findings|OK:' "$log" | tail -1 | cut -c1-200)
    if [ "$rc" -eq 0 ]; then
        echo "PASS  $(printf '%02d' "$n") $name :: $summary"
    else
        echo "FAIL  $(printf '%02d' "$n") $name (exit $rc) :: $summary"
        echo "      log: $log"
        tail -25 "$log"
        exit 1
    fi
}

skip() {
    n=$((n + 1))
    echo "SKIP  $(printf '%02d' "$n") $1 :: $2"
}

versions_single_source() {
    # The same check as the versions-single-source job. Local directories
    # that hold other copies of the tree are also left out.
    local file=.github/versions.json sha matches
    sha=$(jq -r '.jbig2enc_commit' "$file") || return 1
    if [[ ! "$sha" =~ ^[a-f0-9]{40}$ ]]; then
        echo "versions.json jbig2enc_commit is not a 40-hex SHA: $sha"
        return 1
    fi
    matches=$(grep -r --line-number --fixed-strings "$sha" . \
        --exclude-dir=.git --exclude-dir=.worktrees --exclude-dir=.claude \
        --exclude-dir=.venv --exclude-dir=_cache --exclude-dir=_generated \
        --exclude-dir="$log_dir" --exclude="versions.json" \
        | grep -v "$file" || true)
    if [ -n "$matches" ]; then
        echo "JBIG2ENC_COMMIT SHA '$sha' appears outside $file:"
        echo "$matches"
        return 1
    fi
    echo "OK: $sha only appears in $file"
}

linux_unit() {
    # ci.yml job "test" on ubuntu-latest: tesseract-ocr and qpdf from apt,
    # uv sync --dev, pytest tests/unit.
    git archive --format=tar HEAD | docker run --rm -i --cpus 3 --memory "${max_gb}g" \
        -e PYTHON_CPU_COUNT=3 -e OMP_THREAD_LIMIT=1 \
        -e UV_LINK_MODE=copy -e DEBIAN_FRONTEND=noninteractive \
        python:3.14-slim bash -c '
            set -e
            mkdir /src && tar -x -C /src
            apt-get update -qq >/dev/null
            apt-get install -y -qq tesseract-ocr qpdf git >/dev/null
            pip install -q uv
            cd /src
            uv sync --locked --dev -q
            uv run pytest tests/unit -v -p no:cacheprovider
        '
}

echo "local-ci: $(git rev-parse --short HEAD) on $(git rev-parse --abbrev-ref HEAD), logs in $log_dir/"

# --- job: lint ---
step uv-sync uv sync --locked --dev
step ruff-check uv run ruff check hankpdf tests
step ruff-format uv run ruff format --check hankpdf tests
tooling=(
    scripts/bench_competitors.py scripts/bench_corpus.py scripts/bench_encoders.py scripts/bench_fixed.py
    scripts/fetch_corpus.py scripts/measure_ratios.py scripts/run_capped.py
    scripts/make_variant_fixtures.py scripts/pdfjs_walk.py
    scripts/generate_corpus/make_compression_classes.py
    scripts/generate_corpus/make_structure_classes.py
)
step ruff-check-scripts uv run ruff check "${tooling[@]}"
step ruff-format-scripts uv run ruff format --check "${tooling[@]}"
step mypy uv run mypy hankpdf

# --- job: workflow-audit ---
if command -v zizmor > /dev/null; then
    step zizmor zizmor --min-severity=medium .github/workflows/
else
    echo "FAIL  zizmor is not installed (CI uses zizmor==1.24.1: uvx --from zizmor==1.24.1 zizmor ...)"
    exit 1
fi
if command -v actionlint > /dev/null; then
    step actionlint actionlint
else
    echo "FAIL  actionlint is not installed (brew install actionlint)"
    exit 1
fi

# --- job: versions-single-source ---
step versions-single-source versions_single_source

if [ "$lint_only" -eq 1 ]; then
    echo "local-ci: lint, workflow-audit and versions passed (--lint-only: no test ran)"
    exit 0
fi

# --- job: test (macos-latest) ---
step unit-tests uv run python scripts/run_capped.py --max-gb "$max_gb" -- \
    uv run pytest tests/unit -v -p no:cacheprovider --junitxml="$log_dir/unit-tests.xml"

# --- extra: integration tests (hosted CI does not run them) ---
if [ "$run_integration" -eq 1 ]; then
    step integration-tests uv run python scripts/run_capped.py --max-gb "$max_gb" -- \
        uv run pytest tests/integration -v -p no:cacheprovider --junitxml="$log_dir/integration-tests.xml"
else
    skip integration-tests "--no-integration"
fi

# --- job: test (ubuntu-latest) ---
if [ "$run_linux" -eq 0 ]; then
    skip linux-unit-tests "--no-linux"
elif ! command -v docker > /dev/null || ! docker info > /dev/null 2>&1; then
    echo "FAIL  linux-unit-tests: Docker is not available (use --no-linux to leave this step out)"
    exit 1
else
    step linux-unit-tests linux_unit
fi

echo "NOT RUN HERE: test (windows-latest). Only hosted CI can run it."
echo "local-ci: every step passed"
