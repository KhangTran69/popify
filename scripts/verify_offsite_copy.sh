#!/usr/bin/env bash
# CI only: simulate independently mounted custody; remove the source ciphertext
# and verify against the receipt recorded before simulated loss.
verify_offsite_copy() {
  local source=$1 work=$2 receipt digest
  [[ "${CI:-}" == true && "${POPIFY_CONFIRM_DISPOSABLE:-}" == 1 ]]
  mkdir -m 700 "$work/offsite"
  receipt=$(python3 -m scripts.archive_custody copy "$source" "$work/offsite" --confirm-approved-target --confirm-disposable)
  digest=$(python3 -c 'import json,sys; print(json.load(sys.stdin)["sha256"])' <<< "$receipt")
  local recovered="$work/offsite/$(basename "$source")"
  python3 -m scripts.archive_custody verify "$recovered" --expected-sha256 "$digest" >/dev/null
  # Replay must preserve the same receipt and bytes.
  [[ "$(python3 -m scripts.archive_custody copy "$source" "$work/offsite" --confirm-approved-target --confirm-disposable)" == "$receipt" ]]
  rm -- "$source"
  python3 -m scripts.archive_custody verify "$recovered" --expected-sha256 "$digest" >/dev/null
  python3 -m scripts.archive_custody inventory "$work/offsite" --older-than-days 90 >/dev/null
  echo "PASS: synthetic ciphertext custody copy, immutable replay and digest verification after local archive loss" >&2
  printf '%s\n' "$recovered"
}
