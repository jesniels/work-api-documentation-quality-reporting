#!/usr/bin/env bash
#
# run-test-verifiers.sh
#
# Runs test_verifiers.py (build/migration/py/test/test_verifiers.py) against every
# clone-* folder found alongside this script, in verify-only mode (--publishing false).
#
# Discovery:
#   Scans "$script_dir"/clone-* for directories. Each match is expected to be a cloned
#   api/product folder produced by the migration tooling, named "clone-<environment>"
#   (e.g. clone-prod02-c04p). The trailing "-<environment>" segment of the folder name
#   is passed to the verifier as --environment.
#
# Usage:
#   ./run-test-verifiers.sh [--details]
#
# Behavior:
#   - Exits 1 immediately if no clone-* folders are found.
#   - Runs the verifier once per clone-* folder; a failure for any single folder sets
#     the overall exit status to 1 but does not stop processing of remaining folders.
#   - Exits 0 only if every clone-* folder's verifier run succeeded.
#
# Requirements:
#   - python3 available on PATH.
#   - build/migration/py/test/test_verifiers.py present relative to this script.

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
verifier="$script_dir/../build/migration/py/test/test_verifiers.py"
status=0
found_clone=false
details_arguments=()

if [[ "${1:-}" == "--details" ]]; then
    details_arguments=(--details)
    shift
fi
if [[ "$#" -ne 0 ]]; then
    printf 'Usage: %s [--details]\n' "${0##*/}" >&2
    exit 2
fi

for clone_folder in "$script_dir"/clone-*; do
    [[ -d "$clone_folder" ]] || continue
    found_clone=true

    folder_name="${clone_folder##*/}"
    environment="${folder_name##*-}"

    printf '\nRunning verifiers for %s (environment: %s)\n' "$folder_name" "$environment"
    printf -- '------------------------------------------------------------\n'
    python3.14 "$verifier" \
        --clone-folder "$clone_folder" \
        --environment "$environment" \
        --publishing false \
        "${details_arguments[@]}" || status=1
done

if [[ "$found_clone" == false ]]; then
    printf 'No clone-* folders found in %s\n' "$script_dir" >&2
    exit 1
fi

exit "$status"