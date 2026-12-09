#!/usr/bin/env bash
# CI-only replacement-key recovery onto a new volume after synthetic source loss.
set -euo pipefail
[[ "${POPIFY_CONFIRM_DISPOSABLE:-}" == 1 && "${CI:-}" == true ]]
umask 077
work=$(mktemp -d)
export GNUPGHOME="$work/gnupg"
mkdir -m 700 "$GNUPGHOME"
volume=""
switched=0
source scripts/verify_stack_physical.sh
cleanup() {
  if [[ "$switched" == 1 ]]; then
    docker compose -f docker-compose.yml -f "$work/restore.yml" stop n8n api db || true
    docker compose -f docker-compose.yml -f "$work/restore.yml" rm -f n8n api db || true
  fi
  if [[ -n "$volume" ]]; then docker volume rm "$volume" >/dev/null || true; fi
  stack_cleanup
  gpgconf --kill gpg-agent || true
  rm -rf -- "$work"
}
trap cleanup EXIT
# The preceding PostgreSQL outage/restore exercise leaves n8n stopped.
docker compose up -d --no-deps --wait --wait-timeout 180 n8n
id=$(docker compose ps -aq n8n)
source=$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/home/node/.n8n"}}{{.Name}}{{end}}{{end}}' "$id")
image=$(docker inspect --format '{{.Image}}' "$id")
[[ -n "$source" && -n "$image" ]]
digest() {
  # Compare every regular file in the stopped synthetic volume, not only the
  # database and import marker. Hash filenames and contents without printing them.
  docker run --rm --network none --user 0 --mount "type=volume,source=$1,target=/state,readonly" \
    --entrypoint sh "$image" -ec 'set -o pipefail; cd /state; test -s database.sqlite; test -s commerceops-workflows-sha; find . -type f -exec sha256sum {} \; | LC_ALL=C sort | sha256sum'
}
api_image=$(docker inspect --format '{{.Image}}' "$(docker compose ps -q api)")
sqlite_integrity() {
  docker run --rm --network none --read-only --tmpfs /tmp:rw,noexec,nosuid,nodev,size=128m --user 0 \
    --mount "type=volume,source=$1,target=/state,readonly" --entrypoint python "$api_image" -c '
import pathlib, shutil, sqlite3
for name in ("database.sqlite", "database.sqlite-wal", "database.sqlite-journal"):
    source = pathlib.Path("/state") / name
    if source.exists():
        shutil.copyfile(source, pathlib.Path("/tmp") / name)
with sqlite3.connect("/tmp/database.sqlite") as db:
    assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
'
}
gpg --batch --pinentry-mode loopback --passphrase '' --quick-generate-key "PoPify CI n8n <n8n@example.test>" rsa2048 encr 1d >/dev/null 2>&1
recipient=$(gpg --batch --with-colons --list-keys | awk -F: '$1=="fpr"{print $10;exit}')
started=$(date +%s)
source scripts/verify_recovery_keyring.sh
prepare_backup_keyring "$work" "$recipient"
if bash scripts/backup_n8n_encrypted.sh "$recipient" "$work/running.gpg"; then
  echo "Backup of running n8n unexpectedly permitted" >&2; exit 1
fi
[[ ! -e "$work/running.gpg" ]]
docker compose stop n8n
docker compose exec -T api python -m scripts.verify_outage queue --key ci-n8n-restored-volume --confirm-disposable
docker compose exec -T api python -m scripts.verify_restored_workflows --attempt-stage seed --confirm-disposable
# Verify a private temporary copy including any stopped WAL/journal.
# SQLite may replay a journal on that copy, never on the source volume.
sqlite_integrity "$source"
original=$(digest "$source")
bash scripts/backup_n8n_encrypted.sh "$recipient" "$work/n8n.gpg"
if bash scripts/backup_n8n_encrypted.sh "$recipient" "$work/n8n.gpg"; then
  echo "Archive overwrite unexpectedly allowed" >&2; exit 1
fi
source scripts/verify_offsite_copy.sh
recovered=$(verify_offsite_copy "$work/n8n.gpg" "$work")
prepare_recovery_keyring "$work" "$recipient" "$recovered"
stack_capture
old_keyring="$GNUPGHOME"
mkdir -m 700 "$work/new-secret" "$work/new-public" "$work/rotation" "$work/replacement-offsite" "$work/replacement-only"
gpg --homedir "$work/new-secret" --batch --pinentry-mode loopback --passphrase '' --quick-generate-key "Synthetic n8n replacement <n8n-rotation@example.test>" rsa2048 encr 1d >/dev/null 2>&1
new_recipient=$(gpg --homedir "$work/new-secret" --batch --with-colons --list-keys | awk -F: '$1=="fpr"{print $10;exit}')
gpg --homedir "$work/new-secret" --batch --export "$new_recipient" |
  gpg --homedir "$work/new-public" --batch --import >/dev/null 2>&1
old_digest=$(sha256sum "$recovered" | cut -d' ' -f1)
rotation=$(python3 -m scripts.archive_lifecycle rotate "$recovered" "$work/rotation" n8n \
  --expected-sha256 "$old_digest" --old-keyring "$old_keyring" --new-public-keyring "$work/new-public" \
  --new-recipient "$new_recipient" --confirm-approved-rotation)
rotated="$work/rotation/n8n/rotated.gpg"
new_digest=$(python3 -c 'import json,sys;print(json.load(sys.stdin)["rotated_sha256"])' <<< "$rotation")
python3 -m scripts.archive_custody copy "$rotated" "$work/replacement-offsite" --confirm-approved-target --confirm-disposable >/dev/null
replacement="$work/replacement-offsite/rotated.gpg"
python3 -m scripts.archive_custody verify "$replacement" --expected-sha256 "$new_digest" >/dev/null
if gpg --batch --decrypt "$replacement" >/dev/null 2>&1; then
  echo "Old key unexpectedly decrypted replacement n8n archive" >&2; exit 1
fi
gpg --homedir "$work/new-secret" --batch --pinentry-mode loopback --passphrase '' --export-secret-keys "$new_recipient" |
  gpg --homedir "$work/replacement-only" --batch --import >/dev/null 2>&1
stack_rotate_and_lose
# Verify the original volume remained unchanged through capture and rotation.
[[ "$(digest "$source")" == "$original" ]]
# Only delete the disposable Compose-owned n8n volume, not any other volume.
[[ "$(docker volume inspect --format '{{index .Labels "com.docker.compose.volume"}}' "$source")" == n8n_data ]]
[[ "$(docker volume inspect --format '{{index .Labels "com.docker.compose.project"}}' "$source")" == "$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "$id")" ]]
docker compose rm -f n8n >/dev/null
docker volume rm "$source" >/dev/null
gpgconf --homedir "$old_keyring" --kill gpg-agent || true
gpgconf --homedir "$work/gnupg" --kill gpg-agent || true
gpgconf --homedir "$work/new-secret" --kill gpg-agent || true
rm -rf -- "$old_keyring" "$work/gnupg" "$work/new-secret" "$work/rotation" "$work/offsite"
export GNUPGHOME="$work/replacement-only"
if gpg --batch --list-secret-keys "$recipient" >/dev/null 2>&1; then
  echo "Original n8n key unexpectedly available" >&2; exit 1
fi
recovery_started=$(date +%s)
# Remove the original synthetic configuration only after both replacement archives are verified.
rm -- .env
stack_restore
volume="popify-ci-n8n-$(basename "$work" | tr -cd 'a-zA-Z0-9')"
docker volume create "$volume" >/dev/null
gpg --batch --decrypt "$replacement" |
  docker run --rm -i --network none --user 0 --mount "type=volume,source=$volume,target=/state" \
    --entrypoint sh "$image" -ec 'tar -C /state -xf -; chown -R node:node /state'
[[ "$(digest "$volume")" == "$original" ]]
sqlite_integrity "$volume"
echo "PASS: running-volume backup rejected; complete stopped-volume file digest and SQLite integrity match before startup"
cat > "$work/restore.yml" <<EOF
services:
  db:
    environment:
      PGDATA: /var/lib/postgresql/data/base
volumes:
  commerceops_pg:
    external: true
    name: $stack_volume
  n8n_data:
    external: true
    name: $volume
EOF
switched=1
docker compose -f docker-compose.yml -f "$work/restore.yml" up -d --no-deps --force-recreate --wait --wait-timeout 120 db api
docker compose exec -T api python -m scripts.verify_outage pending --key ci-n8n-restored-volume --confirm-disposable
docker compose exec -T api python -m scripts.verify_restored_workflows --attempt-stage pending --confirm-disposable
docker compose -f docker-compose.yml -f "$work/restore.yml" up -d --no-deps --force-recreate --wait --wait-timeout 180 n8n
restored_id=$(docker compose ps -q n8n)
actual=$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/home/node/.n8n"}}{{.Name}}{{end}}{{end}}' "$restored_id")
[[ "$actual" == "$volume" ]]
docker compose exec -T api python -m scripts.verify_outage recovered --key ci-n8n-restored-volume --confirm-disposable
docker compose exec -T api python -m scripts.verify_restored_workflows --attempt-stage recovered --confirm-disposable
# Only publish after the restored marker, exact LSN, authentication and real scheduled
# processing have all been checked. Use source loss, not restore-start, as origin.
verified_service_epoch=$(date +%s)
echo "SYNTHETIC RECOVERY OBJECTIVES $(python3 -m scripts.recovery_objectives --scope synthetic --last-verified-epoch "$stack_target_epoch" --loss-epoch "$stack_loss_epoch" --restored-epoch "$verified_service_epoch")"
# Record this actual isolated recovery's matching stack digest. A copy on
# this CI runner is only a same-device simulation, not verified offsite custody.
mkdir -m 700 "$work/stack-survivor" "$work/stack-health"
cp -a "$work/stack-offsite" "$work/stack-survivor/independent-copy"
python3 - "$work/stack-health/rehearsal.json" "$stack_set_digest" "$stack_loss_epoch" "$stack_target_epoch" "$verified_service_epoch" <<'PY'
import sys
from pathlib import Path
from scripts.recovery_chain import write_private
write_private(Path(sys.argv[1]), {"version": 2, "catalog_sha256": sys.argv[2],
                            "scope": "synthetic", "status": "passed",
                            "loss_epoch": int(sys.argv[3]), "last_verified_epoch": int(sys.argv[4]),
                            "restored_epoch": int(sys.argv[5])})
write_private(Path(sys.argv[1]).with_name("point.json"),
              {"version": 1, "catalog_sha256": sys.argv[2], "scope": "synthetic",
               "verified_point_epoch": int(sys.argv[4])})
PY
# Withhold only the disposable secondary copy to exercise an actual failed health receipt.
mv "$work/stack-survivor/independent-copy" "$work/stack-survivor/withheld-copy"
health_exit=0
python3 -m scripts.stack_health "$work/stack-offsite" "$work/stack-survivor/independent-copy" \
  --expected-sha256 "$stack_set_digest" --rehearsal-file "$work/stack-health/rehearsal.json" \
  --status-file "$work/stack-health/status.json" --max-rehearsal-age-seconds 3600 \
  --require-measured-rehearsal --confirm-disposable > "$work/stack-health/failed.json" || health_exit=$?
[[ "$health_exit" == 2 ]]
python3 - "$work/stack-health/failed.json" "$work/stack-health/status.json" <<'PY'
import json
import sys
from pathlib import Path
failed, receipt = (json.loads(Path(path).read_text()) for path in sys.argv[1:])
assert failed == receipt
assert failed["integrity"] == "verified" and failed["redundancy"] == "failed"
assert failed["key_usability"] == "unavailable"
PY
mv "$work/stack-survivor/withheld-copy" "$work/stack-survivor/independent-copy"
python3 -m scripts.stack_health "$work/stack-offsite" "$work/stack-survivor/independent-copy" \
  --expected-sha256 "$stack_set_digest" --rehearsal-file "$work/stack-health/rehearsal.json" \
  --status-file "$work/stack-health/status.json" --max-rehearsal-age-seconds 3600 \
  --recovery-keyring "$work/replacement-only" --point-witness-file "$work/stack-health/point.json" \
  --require-measured-rehearsal --confirm-disposable > "$work/stack-health/aggregate.json"
python3 - "$work/stack-health/aggregate.json" <<'PY'
import json
import sys
with open(sys.argv[1]) as source:
    result = json.load(source)
assert (result["integrity"], result["redundancy"], result["rehearsal"],
        result["key_usability"]) == ("verified", "verified", "passed", "verified")
assert result["point_scope"] == "synthetic" and 0 <= result["point_age_seconds"] <= 86400
assert result["rehearsal_scope"] == "synthetic"
PY
# Pass only the aggregate synthetic receipts to the actual monitor code inside
# the isolated API image. A missing receipt must not clear a known failure.
python3 -c 'import json,sys; print(json.dumps([json.load(open(path)) for path in sys.argv[1:]]))' \
  "$work/stack-health/failed.json" "$work/stack-health/aggregate.json" |
  docker compose exec -T api python -c '
import json, sys, tempfile, time
from pathlib import Path
from scripts.check_operations import add_stack_health, alert_transitions
from scripts.recovery_chain import write_private

failed, recovered = json.load(sys.stdin)
with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    write_private(root / "failed.json", failed)
    write_private(root / "recovered.json", recovered)
    now = int(time.time())
    previous = {}
    for filename, expected in (("failed.json", "opened"), ("missing.json", None), ("recovered.json", "resolved")):
        snapshot = {"status": "healthy", "alerts": []}
        add_stack_health(snapshot, root / filename, 3600, now,
                         require_key=True, require_point=True, allow_synthetic=True,
                         require_measured_rehearsal=True)
        previous, events = alert_transitions(previous, snapshot, now, 900)
        transitions = [event["transition"] for event in events if event["code"] == "stack_redundancy_failed"]
        assert transitions == ([expected] if expected else [])
        assert ("stack_redundancy_failed" in previous) == (expected != "resolved")
    assert not previous
print("PASS: actual recovery receipt opened alert, missing observation preserved it, verified replacement resolved it")
'
if docker volume inspect "$source" >/dev/null 2>&1; then
  echo "Original disposable n8n source volume unexpectedly exists" >&2; exit 1
fi
echo "PASS: independently bound full-stack catalog rejected missing component; coordinated replacement-key-only physical PostgreSQL, n8n state and configuration restored after synthetic source loss; actual queued order/support and scheduled processing resumed; recovery_seconds=$(($(date +%s)-recovery_started)); elapsed_seconds=$(($(date +%s)-started))"
