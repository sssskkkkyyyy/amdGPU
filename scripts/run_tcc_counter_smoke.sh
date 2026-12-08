#!/usr/bin/env bash
set -u

ROCM_ROOT="${ROCM_ROOT:-/opt/rocm}"
HIPCC="${HIPCC:-$ROCM_ROOT/bin/hipcc}"
ROCPROFV3="${ROCPROFV3:-$ROCM_ROOT/bin/rocprofv3}"
ROCPROFV3_AVAIL="${ROCPROFV3_AVAIL:-$ROCM_ROOT/bin/rocprofv3-avail}"
DEVICE="${1:-0}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT="${2:-results/tcc_counter_smoke_${STAMP}}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
BIN="$ROOT_DIR/build/tcc_counter_smoke"

if [[ -e "$OUT" ]]; then
  echo "Refusing to overwrite existing output: $OUT" >&2
  exit 2
fi
mkdir -p "$OUT/profile"
ARCHIVE="${OUT}.tar.gz"
make_archive() {
  if tar -czf "$ARCHIVE" -C "$(dirname "$OUT")" "$(basename "$OUT")"; then
    echo "archive=$ARCHIVE"
  else
    echo "archive_failed=$ARCHIVE" >&2
  fi
}
trap make_archive EXIT

{
  echo "utc=$STAMP"
  echo "hostname=$(hostname)"
  echo "git_commit=$(git -C "$ROOT_DIR" rev-parse HEAD 2>/dev/null || true)"
  echo "device=$DEVICE"
  echo "rocm_root=$ROCM_ROOT"
  echo "hip_visible_devices=${HIP_VISIBLE_DEVICES-}"
  echo "rocr_visible_devices=${ROCR_VISIBLE_DEVICES-}"
  if [[ -r "$ROCM_ROOT/.info/version" ]]; then
    printf 'rocm_version='
    cat "$ROCM_ROOT/.info/version"
  fi
} > "$OUT/environment.txt"

if command -v rocminfo >/dev/null 2>&1; then
  rocminfo > "$OUT/rocminfo.txt" 2>&1 || true
fi

if [[ -x "$ROCPROFV3" ]]; then
  "$ROCPROFV3" --help > "$OUT/rocprofv3_help.txt" 2>&1 || true
else
  echo "missing executable: $ROCPROFV3" > "$OUT/rocprofv3_help.txt"
fi

if [[ -x "$ROCPROFV3_AVAIL" ]]; then
  "$ROCPROFV3_AVAIL" list --pmc -d "$DEVICE" \
    > "$OUT/available_pmc.txt" 2>&1
  echo "$?" > "$OUT/available_pmc.exit"

  "$ROCPROFV3_AVAIL" pmc-check -d "$DEVICE" TCC_REQ TCC_BUSY \
    > "$OUT/pmc_check.txt" 2>&1
  echo "$?" > "$OUT/pmc_check.exit"
elif [[ -x "$ROCPROFV3" ]]; then
  "$ROCPROFV3" --list-avail > "$OUT/available_pmc.txt" 2>&1
  echo "$?" > "$OUT/available_pmc.exit"
  echo "rocprofv3-avail not installed; compatibility is checked by the actual --pmc profile below." \
    > "$OUT/pmc_check.txt"
else
  echo "missing executable: $ROCPROFV3_AVAIL" > "$OUT/available_pmc.txt"
  echo "missing executable" > "$OUT/pmc_check.txt"
fi

if [[ ! -x "$HIPCC" ]]; then
  echo "missing executable: $HIPCC" >&2
  echo "Results collected so far: $OUT"
  exit 3
fi

mkdir -p "$ROOT_DIR/build"
"$HIPCC" -O2 -std=c++17 "$ROOT_DIR/src/tcc_counter_smoke.cpp" \
  -o "$BIN" > "$OUT/build.log" 2>&1
BUILD_RC=$?
echo "$BUILD_RC" > "$OUT/build.exit"
if [[ "$BUILD_RC" -ne 0 ]]; then
  echo "HIP build failed; see $OUT/build.log"
  echo "Results collected so far: $OUT"
  exit "$BUILD_RC"
fi

if [[ ! -x "$ROCPROFV3" ]]; then
  echo "missing executable: $ROCPROFV3" > "$OUT/profile.log"
  echo "Results collected so far: $OUT"
  exit 4
fi

(
  cd "$OUT/profile"
  "$ROCPROFV3" --pmc TCC_REQ,TCC_BUSY --output-format json -- \
    "$BIN" "$DEVICE"
) > "$OUT/profile.log" 2>&1
PROFILE_RC=$?
echo "$PROFILE_RC" > "$OUT/profile.exit"

if [[ "$PROFILE_RC" -eq 0 ]]; then
  echo "profile_status=complete"
else
  echo "profile_status=failed"
fi
echo "profile_exit=$PROFILE_RC"
echo "output=$OUT"
find "$OUT/profile" -maxdepth 3 -type f -print

exit "$PROFILE_RC"
