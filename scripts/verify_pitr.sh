#!/usr/bin/env bash
# Destructive ONLY to the uniquely created disposable CI containers and volumes.
# No Compose stack, real data, published ports, or external archive service.
set -euo pipefail
[[ "${CI:-}" == true && "${POPIFY_CONFIRM_DISPOSABLE:-}" == 1 ]]
umask 077
work=$(mktemp -d)
prefix="popify-ci-pitr-$(basename "$work" | tr -cd 'a-zA-Z0-9' | tr 'A-Z' 'a-z')"
source="$prefix-source"
target="$prefix-target"
sourcevol="$prefix-data"
stagevol="$prefix-stage"
restorevol="$prefix-restored"
forkvol="$prefix-fork"
forkarchive="$prefix-fork-archive"
forktarget="$prefix-fork-target"
postvol="$prefix-post-base"
posttarget="$prefix-post-target"
rotatedvol="$prefix-rotated"
rotatedtarget="$prefix-rotated-target"
export GNUPGHOME="$work/gnupg"
mkdir -m 700 "$GNUPGHOME"
cleanup() {
  docker rm -f "$source" "$target" "$forktarget" "$posttarget" "$rotatedtarget" >/dev/null 2>&1 || true
  docker volume rm "$sourcevol" "$stagevol" "$restorevol" "$forkvol" "$forkarchive" "$postvol" "$rotatedvol" >/dev/null 2>&1 || true
  gpgconf --kill gpg-agent || true
  docker image rm "$image_tag" >/dev/null 2>&1 || true
  rm -rf -- "$work"
}
trap cleanup EXIT
image_tag="$prefix:ci"
docker build -q -f deploy/postgres-wal.Dockerfile -t "$image_tag" . >/dev/null
image=$(docker image inspect --format '{{.Id}}' "$image_tag")
gpg --batch --pinentry-mode loopback --passphrase '' --quick-generate-key "PoPify CI PITR <pitr@example.test>" rsa2048 encr 1d >/dev/null 2>&1
recipient=$(gpg --batch --with-colons --list-keys | awk -F: '$1=="fpr"{print $10;exit}')
source scripts/verify_recovery_keyring.sh
prepare_backup_keyring "$work" "$recipient"
for vol in "$sourcevol" "$stagevol" "$restorevol" "$forkvol" "$forkarchive" "$postvol" "$rotatedvol"; do
  docker volume create "$vol" >/dev/null
done
docker run --rm --network none --mount "type=volume,source=$stagevol,target=/recovery" \
  --entrypoint sh "$image" -ec 'mkdir -p /recovery/base /recovery/wal /recovery/keyring; chown -R postgres:postgres /recovery; chmod 700 /recovery /recovery/base /recovery/wal /recovery/keyring'
docker run --rm -i --network none --mount "type=volume,source=$stagevol,target=/recovery" \
  --entrypoint sh "$image" -ec 'su-exec postgres gpg --homedir /recovery/keyring --batch --import' < "$work/synthetic-public-key.gpg" >/dev/null 2>&1
# Trust authentication is restricted to this network-none synthetic container.
docker run -d --name "$source" --network none -e POSTGRES_HOST_AUTH_METHOD=trust \
  -e POSTGRES_DB=commerceops -e CI=true -e POPIFY_CONFIRM_DISPOSABLE=1 \
  -e GNUPGHOME=/recovery/keyring -e "WAL_RECIPIENT=$recipient" \
  --mount "type=volume,source=$sourcevol,target=/var/lib/postgresql/data" \
  --mount "type=volume,source=$stagevol,target=/recovery" "$image" \
  postgres -c wal_level=replica -c archive_mode=on -c archive_timeout=60 \
  -c 'archive_command=python3 -m scripts.wal_archive archive "%p" "%f" /recovery/wal "$WAL_RECIPIENT" --confirm-disposable' >/dev/null

sql() {
  local container=$1
  shift
  docker exec -i -u postgres "$container" psql -X -U postgres -d commerceops -v ON_ERROR_STOP=1 "$@"
}
ready() {
  local container=$1
  for ((i=0; i<90; i++)); do
    if docker exec "$container" sh -ec 'test "$(cat /proc/1/comm)" = postgres && pg_isready -q -U postgres -d commerceops' 2>/dev/null; then
      return 0
    fi
    sleep 1
  done
  echo "Isolated PostgreSQL readiness timed out" >&2
  return 1
}
ready "$source"
sql "$source" -c 'CREATE TABLE schema_migrations (version VARCHAR(120) PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())' >/dev/null
for migration in migrations/versions/*.sql; do
  sql "$source" --single-transaction -f - < "$migration" >/dev/null
  sql "$source" -c "INSERT INTO schema_migrations(version) VALUES ('$(basename "$migration")')" >/dev/null
done
sql "$source" <<'SQL' >/dev/null
INSERT INTO deliveries(webhook_id,topic,shop_domain,received_at,status,payload)
VALUES ('pitr-before','orders/create','synthetic.myshopify.com',now(),'received','{}');
INSERT INTO operator_accounts(username,role,password_hash)
VALUES ('synthetic-pitr','admin','synthetic-not-a-password-hash');
INSERT INTO operator_sessions(token_hash,account_id,expires_at)
SELECT 'synthetic-token',id,now()+interval '1 hour' FROM operator_accounts;
INSERT INTO login_buckets(key,failures,expires_at)
VALUES ('synthetic-bucket',1,now()+interval '1 hour');
SQL
docker exec -u postgres "$source" pg_basebackup -U postgres -D /recovery/base \
  --wal-method=stream --checkpoint=fast --no-password
docker exec -u postgres "$source" pg_verifybackup /recovery/base >/dev/null
docker exec -u postgres "$source" cat /recovery/base/backup_manifest > "$work/backup_manifest"
cluster=$(sql "$source" -Atc "SELECT system_identifier FROM pg_control_system()")
segment_size=$(sql "$source" -Atc "SELECT pg_size_bytes(current_setting('wal_segment_size'))")
# Exercise an archiver/database restart between the base and target.
docker restart "$source" >/dev/null
ready "$source"
# Commit evidence after the base backup, then create the explicit recovery target.
sql "$source" <<'SQL' >/dev/null
INSERT INTO deliveries(webhook_id,topic,shop_domain,received_at,status,payload)
VALUES ('pitr-at-target','orders/create','synthetic.myshopify.com',now(),'received','{}');
INSERT INTO audit_events(correlation_id,entity_type,entity_id,event,actor,details,created_at)
SELECT 'synthetic-pitr','delivery',id,'received','synthetic','{}',now()
FROM deliveries WHERE webhook_id='pitr-at-target';
SQL
target_epoch=$(date +%s)
target_lsn=$(sql "$source" -Atc "SELECT pg_create_restore_point('popify_ci_target')")
# Force a segment boundary so recovery really requires archived WAL.
sql "$source" -c 'SELECT pg_switch_wal()' >/dev/null
sql "$source" <<'SQL' >/dev/null
DELETE FROM deliveries WHERE webhook_id='pitr-before';
INSERT INTO deliveries(webhook_id,topic,shop_domain,received_at,status,payload)
VALUES ('pitr-after-target','orders/create','synthetic.myshopify.com',now(),'received','{}');
SQL
segment=$(sql "$source" -Atc 'SELECT pg_walfile_name(pg_current_wal_insert_lsn())')
[[ "$segment" =~ ^[0-9A-F]{24}$ ]]
sql "$source" -c 'SELECT pg_switch_wal()' >/dev/null
for ((i=0; i<90; i++)); do
  if docker exec "$source" test -s "/recovery/wal/$segment/receipt.json"; then break; fi
  sleep 1
done
docker exec "$source" test -s "/recovery/wal/$segment/receipt.json"
# The archiver marks completion only after the archive command has succeeded.
for ((i=0; i<90; i++)); do
  if [[ "$(sql "$source" -Atc "SELECT count(*) FROM pg_stat_archiver WHERE last_archived_wal >= '$segment'")" == 1 ]]; then break; fi
  sleep 1
done
[[ "$(sql "$source" -Atc "SELECT count(*) FROM pg_stat_archiver WHERE last_archived_wal >= '$segment'")" == 1 ]]
[[ "$(sql "$source" -Atc "SELECT string_agg(webhook_id,',' ORDER BY webhook_id) FROM deliveries")" == pitr-after-target,pitr-at-target ]]
# Build the independent catalog from PostgreSQL's own backup manifest.
mkdir -m 700 "$work/original" "$work/local" "$work/local/wal" "$work/offsite"
names=$(python3 -m scripts.recovery_chain names "$work/backup_manifest" --target-lsn "$target_lsn" --segment-size "$segment_size")
test -n "$names"
while IFS= read -r name; do
  for ((i=0; i<90; i++)); do
    if docker exec -u postgres "$source" test -s "/recovery/wal/$name/receipt.json"; then break; fi
    sleep 1
  done
  mkdir -m 700 "$work/local/wal/$name"
  for file in segment.gpg receipt.json; do
    docker exec -u postgres "$source" cat "/recovery/wal/$name/$file" > "$work/local/wal/$name/$file"
  done
done <<< "$names"
docker stop "$source" >/dev/null
loss_epoch=$(date +%s)
docker run --rm --network none --mount "type=volume,source=$stagevol,target=/recovery,readonly" \
  --entrypoint sh "$image" -ec 'tar -C /recovery -cf - base' |
  gpg --batch --yes --trust-model always --recipient "$recipient" --encrypt --output "$work/original/base.gpg"
python3 -m scripts.archive_custody copy "$work/original/base.gpg" "$work/local" --confirm-approved-target --confirm-disposable >/dev/null
catalog_digest=$(python3 -m scripts.recovery_chain seal "$work/local" "$work/backup_manifest" --cluster "$cluster" \
  --target popify_ci_target --target-lsn "$target_lsn" --segment-size "$segment_size" --base-recipient "$recipient")
python3 -m scripts.recovery_chain replicate "$work/local" "$work/offsite/recovery" --expected-sha256 "$catalog_digest" --confirm-approved-target --confirm-disposable
# Immutable replay and independent ciphertext-only custody.
python3 -m scripts.recovery_chain replicate "$work/local" "$work/offsite/recovery" --expected-sha256 "$catalog_digest" --confirm-approved-target --confirm-disposable >/dev/null
recovered="$work/offsite/recovery"
# Negative preflight: a missing segment and tampered ciphertext must fail.
first=$(head -n 1 <<< "$names")
mv "$recovered/wal/$first" "$work/missing-segment"
if python3 -m scripts.recovery_chain verify "$recovered" --expected-sha256 "$catalog_digest" >/dev/null; then
  echo "Unexpected acceptance of missing WAL" >&2; exit 1
fi
mv "$work/missing-segment" "$recovered/wal/$first"
cp "$recovered/wal/$first/segment.gpg" "$work/original-segment.gpg"
printf 'corrupt' >> "$recovered/wal/$first/segment.gpg"
if python3 -m scripts.recovery_chain verify "$recovered" --expected-sha256 "$catalog_digest" >/dev/null; then
  echo "Unexpected acceptance of corrupt WAL" >&2; exit 1
fi
mv "$work/original-segment.gpg" "$recovered/wal/$first/segment.gpg"
chmod 600 "$recovered/wal/$first/segment.gpg"
python3 -m scripts.recovery_chain verify "$recovered" --expected-sha256 "$catalog_digest" >/dev/null
# Simulate loss of the original database, base backup, archive, and staging volumes.
docker rm "$source" >/dev/null
docker volume rm "$sourcevol" "$stagevol" >/dev/null
rm -rf -- "$work/local" "$work/original" "$work/backup_manifest"
started=$(date +%s)
# The public-only archive keyring cannot materialize any WAL, and a failed
# decryption must not leave a usable-looking destination.
if python3 -m scripts.recovery_chain restore-wal "$recovered" "$work/wrong-key-wal" --expected-sha256 "$catalog_digest" >/dev/null; then
  echo "Unexpected WAL recovery without private key" >&2; exit 1
fi
test ! -e "$work/wrong-key-wal"
prepare_recovery_keyring "$work" "$recipient" "$recovered/base.gpg"
python3 -m scripts.recovery_chain restore-wal "$recovered" "$work/restored-wal" --expected-sha256 "$catalog_digest"
gpg --batch --decrypt "$recovered/base.gpg" |
  docker run --rm -i --network none --mount "type=volume,source=$restorevol,target=/restore" \
    --entrypoint sh "$image" -ec 'tar -C /restore -xf -; mkdir -m 700 /restore/wal; chown -R postgres:postgres /restore; chmod 700 /restore /restore/base'
tar -C "$work/restored-wal" -cf - . |
  docker run --rm -i --network none --mount "type=volume,source=$restorevol,target=/restore" \
    --entrypoint sh "$image" -ec 'tar -C /restore/wal -xf -; chown -R postgres:postgres /restore/wal'
expected_manifest=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["base_manifest_sha256"])' "$recovered/catalog.json")
actual_manifest=$(docker run --rm --network none --mount "type=volume,source=$restorevol,target=/restore,readonly" \
  --entrypoint sha256sum "$image" /restore/base/backup_manifest | cut -d' ' -f1)
[[ "$actual_manifest" == "$expected_manifest" ]]
docker run --rm --network none --user postgres --mount "type=volume,source=$restorevol,target=/restore,readonly" \
  --entrypoint pg_verifybackup "$image" /restore/base >/dev/null
docker run --rm -i --network none --user postgres --mount "type=volume,source=$restorevol,target=/restore" \
  --entrypoint sh "$image" -ec 'cat >> /restore/base/postgresql.auto.conf; touch /restore/base/recovery.signal' <<'CONF'
archive_mode = on
archive_command = 'python3 -m scripts.wal_archive archive "%p" "%f" /fork-custody/wal "$WAL_RECIPIENT" --confirm-disposable'
restore_command = 'cp /var/lib/postgresql/data/wal/%f %p'
recovery_target_name = 'popify_ci_target'
recovery_target_action = 'promote'
recovery_target_timeline = 'current'
CONF
docker run --rm --network none --mount "type=volume,source=$forkarchive,target=/fork-custody" \
  --entrypoint sh "$image" -ec 'mkdir -p /fork-custody/wal /fork-custody/keyring; chown -R postgres:postgres /fork-custody; chmod 700 /fork-custody /fork-custody/wal /fork-custody/keyring'
docker run --rm -i --network none --mount "type=volume,source=$forkarchive,target=/fork-custody" \
  --entrypoint sh "$image" -ec 'su-exec postgres gpg --homedir /fork-custody/keyring --batch --import' < "$work/synthetic-public-key.gpg" >/dev/null 2>&1
docker run -d --name "$target" --network none -e PGDATA=/var/lib/postgresql/data/base \
  -e CI=true -e POPIFY_CONFIRM_DISPOSABLE=1 -e GNUPGHOME=/fork-custody/keyring -e "WAL_RECIPIENT=$recipient" \
  --mount "type=volume,source=$restorevol,target=/var/lib/postgresql/data" \
  --mount "type=volume,source=$forkarchive,target=/fork-custody" "$image" >/dev/null
ready "$target"
for ((i=0; i<90; i++)); do
  if [[ "$(sql "$target" -Atc 'SELECT pg_is_in_recovery()' 2>/dev/null || true)" == f ]]; then break; fi
  sleep 1
done
[[ "$(sql "$target" -Atc 'SELECT pg_is_in_recovery()')" == f ]]
[[ "$(sql "$target" -Atc "SELECT string_agg(webhook_id,',' ORDER BY webhook_id) FROM deliveries")" == pitr-at-target,pitr-before ]]
[[ "$(sql "$target" -Atc "SELECT count(*) FROM audit_events WHERE correlation_id='synthetic-pitr'")" == 1 ]]
[[ "$(sql "$target" -Atc 'SELECT count(*) FROM schema_migrations')" == "$(find migrations/versions -name '*.sql' | wc -l | tr -d ' ')" ]]
[[ "$(sql "$target" -Atc 'SELECT count(*) FROM operator_sessions')" == 1 ]]
[[ "$(sql "$target" -Atc 'SELECT count(*) FROM login_buckets')" == 1 ]]
# No source exists and the new target has no network; revoke restored authentication.
sql "$target" --single-transaction -c 'SELECT pg_advisory_xact_lock(607291041); DELETE FROM operator_sessions; DELETE FROM login_buckets;' >/dev/null
[[ "$(sql "$target" -Atc 'SELECT count(*) FROM operator_sessions')" == 0 ]]
[[ "$(sql "$target" -Atc 'SELECT count(*) FROM login_buckets')" == 0 ]]
[[ "$(sql "$target" -Atc 'SELECT count(*) FROM operator_accounts')" == 1 ]]
[[ "$(sql "$target" -Atc 'SELECT count(*) FROM deliveries')" == 2 ]]
[[ "$(sql "$target" -Atc 'SELECT system_identifier FROM pg_control_system()')" == "$cluster" ]]
completed=$(date +%s)
duration=$((completed-started))
echo "PASS: PostgreSQL 16 encrypted base and continuous encrypted WAL chain restored to named target after source volume loss; missing/corrupt/wrong-key WAL rejected; post-target change absent; authentication revoked; elapsed_seconds=$duration; selected_target_age_at_source_stop_seconds=$((loss_epoch-target_epoch))"
# Rebuild a second ciphertext-only copy after successful recovery. Verify
# the health receipt against actual restored evidence and then inject loss of
# the redundant copy, without touching the surviving recovery set.
mkdir -m 700 "$work/second" "$work/health"
python3 -m scripts.recovery_chain replicate "$recovered" "$work/second/recovery" --expected-sha256 "$catalog_digest" --confirm-approved-target --confirm-disposable >/dev/null
python3 - "$recovered" "$work/second/recovery" "$work/health" "$catalog_digest" "$completed" "$loss_epoch" "$target_epoch" <<'PY'
import sys
from pathlib import Path
from scripts.recovery_chain import write_private
from scripts.recovery_health import publish
primary, secondary, root = map(Path, sys.argv[1:4])
digest, completed, loss, point = sys.argv[4], *map(int, sys.argv[5:])
evidence = root / "rehearsal.json"
write_private(evidence, {"version": 2, "catalog_sha256": digest, "scope": "synthetic",
                         "status": "passed", "restored_epoch": completed,
                         "loss_epoch": loss, "last_verified_epoch": point})
options = {"maximum_rehearsal_age": 3600, "require_distinct_device": False,
           "require_measured_rehearsal": True, "allow_synthetic": True}
healthy = publish(root / "health.json", primary, secondary, digest, evidence, **options)
assert (healthy["integrity"], healthy["redundancy"], healthy["rehearsal"]) == ("verified", "verified", "passed")
assert healthy["rehearsal_scope"] == "synthetic"
# A second name for mutable status cannot become an independent recovery claim.
import os
from scripts.recovery_health import read_status
health = root / "health.json"
alias = root / "health-alias.json"
os.link(health, alias)
assert read_status(health, healthy["checked_at_epoch"], 60) is None
try:
    publish(health, primary, secondary, digest, evidence, **options)
except ValueError:
    pass
else:
    raise AssertionError("Aliased recovery health was overwritten")
assert health.samefile(alias)
alias.unlink()
assert read_status(health, healthy["checked_at_epoch"], 60)["integrity"] == "verified"
print("PASS: actual recovery receipt rejected while multiply linked; preserved original")
from scripts.recovery_binding import publish_expected
key = root / "synthetic-binding-key"
key.write_bytes(b"x" * 32)
key.chmod(0o600)
expected = root / "expected-generation"
wrong = root / "different-generation"
publish_expected(expected, key, "postgres", digest)
publish_expected(wrong, key, "stack", digest)
assert read_status(health, healthy["checked_at_epoch"], 3600, expected_binding_file=expected) is None
bound = publish(health, primary, secondary, digest, evidence, binding_key_file=key, **options)
assert bound["version"] == 6
assert read_status(health, bound["checked_at_epoch"], 3600, expected_binding_file=wrong) is None
assert read_status(health, bound["checked_at_epoch"], 3600, expected_binding_file=expected)["integrity"] == "verified"
assert read_status(health, bound["checked_at_epoch"], 3600) is None
expiry = bound["rehearsal_valid_until_epoch"]
assert read_status(health, expiry, 3600, expected_binding_file=expected)["rehearsal"] == "passed"
expired = read_status(health, expiry + 1, 3601, expected_binding_file=expected)
assert expired["rehearsal"] == "unavailable" and expired["integrity"] == "verified"
print("PASS: actual catalog-bound rehearsal expires independently of receipt freshness")
print("PASS: actual recovery generation bound to independently selected expectation")
secondary.rename(secondary.with_name("temporarily-unavailable"))
before = health.read_bytes()
try:
    publish(health, primary, secondary, digest, evidence, **options)
except ValueError as exc:
    assert "cannot be downgraded" in str(exc)
else:
    raise AssertionError("Bound recovery receipt was downgraded")
assert health.read_bytes() == before
degraded = publish(health, primary, secondary, digest, evidence, binding_key_file=key, **options)
assert (degraded["integrity"], degraded["redundancy"], degraded["rehearsal"]) == ("verified", "failed", "passed")
assert read_status(health, degraded["checked_at_epoch"], 60, expected_binding_file=expected)["redundancy"] == "failed"
assert read_status(health, degraded["checked_at_epoch"], 60) is None
print("PASS: actual recovery-set health verified against successful rehearsal; lost redundant copy detected")
PY

# The recovered target is now an actual new PostgreSQL timeline. Extend the
# original encrypted base's recovery range to a named target on that fork.
# Also capture a fresh physical base AFTER promotion, before the fork write.
docker exec -u postgres "$target" mkdir -m 700 /fork-custody/postbase
docker exec -u postgres "$target" python3 -m scripts.physical_capture /fork-custody/postbase/base --expected-cluster "$cluster" --user postgres --database commerceops
docker exec -u postgres "$target" pg_verifybackup /fork-custody/postbase/base >/dev/null
docker exec -u postgres "$target" cat /fork-custody/postbase/base/backup_manifest > "$work/post-manifest"
mkdir -m 700 "$work/post-original" "$work/post-local" "$work/post-local/wal" "$work/post-offsite"
# Only ciphertext leaves the disposable backup volume.
docker exec -u postgres "$target" tar -C /fork-custody/postbase -cf - base |
  gpg --batch --yes --trust-model always --recipient "$recipient" --encrypt --output "$work/post-original/base.gpg"
python3 -m scripts.archive_custody copy "$work/post-original/base.gpg" "$work/post-local" --confirm-approved-target --confirm-disposable >/dev/null
sql "$target" <<'SQL' >/dev/null
INSERT INTO deliveries(webhook_id,topic,shop_domain,received_at,status,payload)
VALUES ('pitr-fork-before','orders/create','synthetic.myshopify.com',now(),'received','{}');
SQL
fork_epoch=$(date +%s)
fork_lsn=$(sql "$target" -Atc "SELECT pg_create_restore_point('popify_fork_target')")
fork_segment=$(sql "$target" -Atc 'SELECT pg_walfile_name(pg_current_wal_insert_lsn())')
fork_tli_hex=${fork_segment:0:8}
fork_tli=$((16#$fork_tli_hex))
[[ "$fork_tli" -gt 1 ]]
sql "$target" <<'SQL' >/dev/null
INSERT INTO deliveries(webhook_id,topic,shop_domain,received_at,status,payload)
VALUES ('pitr-fork-after','orders/create','synthetic.myshopify.com',now(),'received','{}');
SQL
sql "$target" -c 'SELECT pg_switch_wal()' >/dev/null
mkdir -m 700 "$work/fork-local" "$work/fork-local/wal" "$work/history" "$work/fork-offsite"
docker exec -u postgres "$target" cat "/var/lib/postgresql/data/base/pg_wal/$fork_tli_hex.history" > "$work/history/$fork_tli_hex.history"
# Recover the original verified base manifest from its encrypted archive,
# not the now-mutated promoted data directory.
gpg --batch --decrypt "$recovered/base.gpg" | tar -xOf - base/backup_manifest > "$work/fork-manifest"
python3 -m scripts.archive_custody copy "$recovered/base.gpg" "$work/fork-local" --confirm-approved-target --confirm-disposable >/dev/null
fork_names=$(python3 - "$work/fork-manifest" "$work/history/$fork_tli_hex.history" "$fork_lsn" "$segment_size" "$fork_tli" <<'PY'
import sys
from pathlib import Path
from scripts.recovery_chain import backup_range, fork_names, parse_history
manifest, history, target, size, timeline = sys.argv[1:]
size, timeline = int(size), int(timeline)
base_tli, start, end, _ = backup_range(manifest, target, size)
print("\n".join(fork_names(base_tli, start, end, target, size, timeline, parse_history(Path(history).read_bytes(), timeline))))
PY
)
while IFS= read -r name; do
  if [[ -d "$recovered/wal/$name" ]]; then
    cp -a "$recovered/wal/$name" "$work/fork-local/wal/$name"
  else
    for ((i=0; i<90; i++)); do
      if docker exec -u postgres "$target" test -s "/fork-custody/wal/$name/receipt.json"; then break; fi
      sleep 1
    done
    mkdir -m 700 "$work/fork-local/wal/$name"
    for file in segment.gpg receipt.json; do
      docker exec -u postgres "$target" cat "/fork-custody/wal/$name/$file" > "$work/fork-local/wal/$name/$file"
    done
  fi
done <<< "$fork_names"
fork_digest=$(python3 -m scripts.recovery_chain seal "$work/fork-local" "$work/fork-manifest" --cluster "$cluster" \
  --target popify_fork_target --target-lsn "$fork_lsn" --segment-size "$segment_size" --base-recipient "$recipient" \
  --target-timeline "$fork_tli" --history-dir "$work/history")
python3 -m scripts.recovery_chain replicate "$work/fork-local" "$work/fork-offsite/recovery" --expected-sha256 "$fork_digest" --confirm-approved-target --confirm-disposable
# Seal the post-promotion base using actual history and only its own WAL range.
post_names=$(python3 - "$work/post-manifest" "$work/history/$fork_tli_hex.history" "$fork_lsn" "$segment_size" "$fork_tli" <<'PY'
import sys
from pathlib import Path
from scripts.recovery_chain import backup_range, parse_history, post_promotion_names
manifest, history, target, size, timeline = sys.argv[1:]
size, timeline = int(size), int(timeline)
base_tli, start, end, _ = backup_range(manifest, target, size)
assert base_tli == timeline
print("\n".join(post_promotion_names(base_tli, start, end, target, size, timeline, parse_history(Path(history).read_bytes(), timeline))))
PY
)
while IFS= read -r name; do
  for ((i=0; i<90; i++)); do
    if docker exec -u postgres "$target" test -s "/fork-custody/wal/$name/receipt.json"; then break; fi
    sleep 1
  done
  mkdir -m 700 "$work/post-local/wal/$name"
  for file in segment.gpg receipt.json; do
    docker exec -u postgres "$target" cat "/fork-custody/wal/$name/$file" > "$work/post-local/wal/$name/$file"
  done
done <<< "$post_names"
post_digest=$(python3 -m scripts.recovery_chain seal "$work/post-local" "$work/post-manifest" --cluster "$cluster" \
  --target popify_fork_target --target-lsn "$fork_lsn" --segment-size "$segment_size" --base-recipient "$recipient" \
  --target-timeline "$fork_tli" --history-dir "$work/history")
python3 -m scripts.recovery_chain replicate "$work/post-local" "$work/post-offsite/recovery" --expected-sha256 "$post_digest" --confirm-approved-target --confirm-disposable
rm -rf -- "$work/post-local" "$work/post-original" "$work/post-manifest"
# A different history cannot be substituted for the independently sealed ancestry.
printf '1 0/1 conflicting\n' > "$work/history/$fork_tli_hex.history"
if python3 -m scripts.recovery_chain seal "$work/fork-local" "$work/fork-manifest" --cluster "$cluster" \
  --target popify_fork_target --target-lsn "$fork_lsn" --segment-size "$segment_size" --base-recipient "$recipient" \
  --target-timeline "$fork_tli" --history-dir "$work/history" >/dev/null; then
  echo "Unexpected conflicting fork acceptance" >&2; exit 1
fi
docker rm -f "$target" >/dev/null
docker volume rm "$restorevol" "$forkarchive" >/dev/null
fork_loss=$(date +%s)
rm -rf -- "$work/fork-local" "$work/history" "$work/fork-manifest" "$work/restored-wal"
fork_started=$(date +%s)
fork_set="$work/fork-offsite/recovery"
python3 -m scripts.recovery_chain restore-wal "$fork_set" "$work/fork-wal" --expected-sha256 "$fork_digest"
gpg --batch --decrypt "$fork_set/base.gpg" |
  docker run --rm -i --network none --mount "type=volume,source=$forkvol,target=/restore" \
    --entrypoint sh "$image" -ec 'tar -C /restore -xf -; mkdir -m 700 /restore/wal; chown -R postgres:postgres /restore; chmod 700 /restore /restore/base'
tar -C "$work/fork-wal" -cf - . |
  docker run --rm -i --network none --mount "type=volume,source=$forkvol,target=/restore" \
    --entrypoint sh "$image" -ec 'tar -C /restore/wal -xf -; chown -R postgres:postgres /restore/wal'
docker run --rm --network none --user postgres --mount "type=volume,source=$forkvol,target=/restore,readonly" \
  --entrypoint pg_verifybackup "$image" /restore/base >/dev/null
# The independently verified catalog chooses the exact LSN and timeline.
# Keep the default pause until the disposable target's records are checked.
{
  printf "%s\n" "archive_mode = off" "restore_command = 'cp /var/lib/postgresql/data/wal/%f %p'"
  python3 -m scripts.recovery_chain target-settings "$fork_set" --expected-sha256 "$fork_digest"
} | docker run --rm -i --network none --user postgres --mount "type=volume,source=$forkvol,target=/restore" \
  --entrypoint sh "$image" -ec 'cat >> /restore/base/postgresql.auto.conf; touch /restore/base/recovery.signal'
docker run -d --name "$forktarget" --network none -e PGDATA=/var/lib/postgresql/data/base \
  --mount "type=volume,source=$forkvol,target=/var/lib/postgresql/data" "$image" >/dev/null
ready "$forktarget"
for ((i=0; i<90; i++)); do
  if [[ "$(sql "$forktarget" -Atc 'SELECT pg_get_wal_replay_pause_state()' 2>/dev/null || true)" == paused ]]; then break; fi
  sleep 1
done
[[ "$(sql "$forktarget" -Atc 'SELECT pg_get_wal_replay_pause_state()')" == paused ]]
if [[ "$(sql "$forktarget" -Atc "SELECT pg_last_wal_replay_lsn() = '$fork_lsn'::pg_lsn")" != t ]]; then
  echo "Paused replay did not match the sealed recovery boundary; refusing promotion" >&2
  exit 1
fi
echo "PASS: paused replay LSN exactly matches the sealed end-of-record boundary"
[[ "$(sql "$forktarget" -Atc 'SELECT pg_is_in_recovery()')" == t ]]
[[ "$(sql "$forktarget" -Atc 'SELECT system_identifier FROM pg_control_system()')" == "$cluster" ]]
[[ "$(sql "$forktarget" -Atc "SELECT string_agg(webhook_id,',' ORDER BY webhook_id) FROM deliveries")" == pitr-at-target,pitr-before,pitr-fork-before ]]
[[ "$(sql "$forktarget" -Atc 'SELECT count(*) FROM operator_sessions')" == 0 ]]
[[ "$(sql "$forktarget" -Atc 'SELECT count(*) FROM login_buckets')" == 0 ]]
# Start the stable-primary capture coordinator while recovery is paused.
# It must refuse publication and retry across the actual promotion.
docker exec -u postgres "$forktarget" python3 -m scripts.physical_capture /var/lib/postgresql/data/capture-after-promotion \
  --expected-cluster "$cluster" --user postgres --database commerceops --attempts 20 --delay 1 \
  > "$work/capture-result.json" 2> "$work/capture-progress.log" &
capture_pid=$!
for ((i=0; i<30; i++)); do
  if grep -q 'capture_retry' "$work/capture-progress.log"; then break; fi
  sleep 1
done
grep -q 'capture_retry' "$work/capture-progress.log"
docker exec -u postgres "$forktarget" test ! -e /var/lib/postgresql/data/capture-after-promotion
# Explicit disposable promotion only after the paused recovery evidence passes.
sql "$forktarget" -c 'SELECT pg_wal_replay_resume()' >/dev/null
for ((i=0; i<90; i++)); do
  if [[ "$(sql "$forktarget" -Atc 'SELECT pg_is_in_recovery()' 2>/dev/null || true)" == f ]]; then break; fi
  sleep 1
done
[[ "$(sql "$forktarget" -Atc 'SELECT pg_is_in_recovery()')" == f ]]
wait "$capture_pid"
docker exec -u postgres "$forktarget" pg_verifybackup /var/lib/postgresql/data/capture-after-promotion >/dev/null
python3 - "$work/capture-result.json" "$fork_tli" <<'PY'
import json,sys
result=json.load(open(sys.argv[1]))
assert result["status"] == "captured" and result["attempts"] > 1 and result["timeline"] > int(sys.argv[2])
PY
echo "PASS: coordinated physical capture waited across actual PostgreSQL promotion and published a new verified primary base"
echo "PASS: exact-LSN paused descendant timeline PITR from original base and encrypted ancestry after promoted-source loss; conflicting history rejected; branch and parent post-target writes excluded; elapsed_seconds=$(($(date +%s)-fork_started)); selected_target_age_at_source_stop_seconds=$((fork_loss-fork_epoch))"

# Reusable synthetic-only restore: verify manifest and control identity before
# starting PostgreSQL, then check exact paused LSN and application records.
restore_selected() {
  local set=$1 digest=$2 volume=$3 instance=$4 plaintext=$5
  python3 -m scripts.recovery_chain restore-wal "$set" "$plaintext" --expected-sha256 "$digest"
  gpg --batch --decrypt "$set/base.gpg" |
    docker run --rm -i --network none --mount "type=volume,source=$volume,target=/restore" \
      --entrypoint sh "$image" -ec 'tar -C /restore -xf -; mkdir -m 700 /restore/wal; chown -R postgres:postgres /restore; chmod 700 /restore /restore/base'
  tar -C "$plaintext" -cf - . |
    docker run --rm -i --network none --mount "type=volume,source=$volume,target=/restore" \
      --entrypoint sh "$image" -ec 'tar -C /restore/wal -xf -; chown -R postgres:postgres /restore/wal'
  local expected_manifest actual_manifest actual_cluster
  expected_manifest=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["base_manifest_sha256"])' "$set/catalog.json")
  actual_manifest=$(docker run --rm --network none --mount "type=volume,source=$volume,target=/restore,readonly" \
    --entrypoint sha256sum "$image" /restore/base/backup_manifest | cut -d' ' -f1)
  [[ "$expected_manifest" == "$actual_manifest" ]]
  docker run --rm --network none --user postgres --mount "type=volume,source=$volume,target=/restore,readonly" \
    --entrypoint pg_verifybackup "$image" /restore/base >/dev/null
  actual_cluster=$(docker run --rm --network none --user postgres -e LC_ALL=C --mount "type=volume,source=$volume,target=/restore,readonly" \
    --entrypoint pg_controldata "$image" /restore/base | awk -F: '/Database system identifier/{gsub(/ /,"",$2);print $2}')
  [[ "$actual_cluster" == "$cluster" ]]
  # The post-promotion backup includes the prior rehearsal's recovery
  # configuration; replace it in this disposable clone, not in custody.
  {
    printf "%s\n" "archive_mode = off" "restore_command = 'cp /var/lib/postgresql/data/wal/%f %p'"
    python3 -m scripts.recovery_chain target-settings "$set" --expected-sha256 "$digest"
  } | docker run --rm -i --network none --user postgres --mount "type=volume,source=$volume,target=/restore" \
    --entrypoint sh "$image" -ec 'cat > /restore/base/postgresql.auto.conf; touch /restore/base/recovery.signal'
  docker run -d --name "$instance" --network none -e PGDATA=/var/lib/postgresql/data/base \
    --mount "type=volume,source=$volume,target=/var/lib/postgresql/data" "$image" >/dev/null
  ready "$instance"
  for ((i=0; i<90; i++)); do
    if [[ "$(sql "$instance" -Atc 'SELECT pg_get_wal_replay_pause_state()' 2>/dev/null || true)" == paused ]]; then break; fi
    sleep 1
  done
  [[ "$(sql "$instance" -Atc 'SELECT pg_get_wal_replay_pause_state()')" == paused ]]
  [[ "$(sql "$instance" -Atc "SELECT pg_last_wal_replay_lsn() = '$fork_lsn'::pg_lsn")" == t ]]
  [[ "$(sql "$instance" -Atc 'SELECT system_identifier FROM pg_control_system()')" == "$cluster" ]]
  [[ "$(sql "$instance" -Atc "SELECT string_agg(webhook_id,',' ORDER BY webhook_id) FROM deliveries")" == pitr-at-target,pitr-before,pitr-fork-before ]]
  [[ "$(sql "$instance" -Atc 'SELECT count(*) FROM operator_sessions')" == 0 ]]
  [[ "$(sql "$instance" -Atc 'SELECT count(*) FROM login_buckets')" == 0 ]]
  sql "$instance" -c 'SELECT pg_wal_replay_resume()' >/dev/null
  for ((i=0; i<90; i++)); do
    if [[ "$(sql "$instance" -Atc 'SELECT pg_is_in_recovery()' 2>/dev/null || true)" == f ]]; then break; fi
    sleep 1
  done
  [[ "$(sql "$instance" -Atc 'SELECT pg_is_in_recovery()')" == f ]]
}
post_started=$(date +%s)
restore_selected "$work/post-offsite/recovery" "$post_digest" "$postvol" "$posttarget" "$work/post-wal"
echo "PASS: post-promotion physical base restored from encrypted version 3 catalog at exact selected LSN after original source loss; elapsed_seconds=$(($(date +%s)-post_started))"

# Verify shared dependencies against the actual parent and descendant sets;
# simulate reversible retirement of one independently verified redundant copy.
mkdir -m 700 "$work/fork-second" "$work/retention-health"
python3 -m scripts.recovery_chain replicate "$fork_set" "$work/fork-second/recovery" --expected-sha256 "$fork_digest" --confirm-approved-target --confirm-disposable >/dev/null
python3 - "$recovered" "$catalog_digest" "$fork_set" "$fork_digest" "$work/fork-second/recovery" "$work/retention-health" "$recipient" <<'PY'
import sys
from pathlib import Path
from scripts.recovery_chain import write_private
from scripts.recovery_retention import plan, publish_health, quarantine
parent, parent_digest, fork, fork_digest, spare, health_dir, key = sys.argv[1:]
entries = [{"id": "parent", "catalog_sha256": parent_digest, "copies": [parent]},
           {"id": "fork", "catalog_sha256": fork_digest, "copies": [fork, spare]}]
review = plan(entries, candidate_key=key, require_distinct_device=False)
assert review["shared_wal_objects"] > 0 and review["shared_base_objects"] == 1
assert review["candidate_key_referenced_sets"] == 2 and not review["key_retirement_authorized"]
assert quarantine(spare, fork, fork_digest, require_distinct_device=False)["status"] == "eligible_quarantine"
assert quarantine(spare, fork, fork_digest, apply=True, require_distinct_device=False)["status"] == "quarantined"
assert quarantine(spare, fork, fork_digest, apply=True, rollback=True, require_distinct_device=False)["status"] == "active"
inventory = Path(health_dir) / "inventory.json"
write_private(inventory, {"version": 1, "sets": entries})
status = publish_health(Path(health_dir) / "retention.json", inventory, candidate_key=key, require_distinct_device=False)
assert status["inventory"] == "verified" and status["key_review"] == "referenced"
assert status["redundancy"] == "failed"  # parent has only one active registered copy
print("PASS: actual parent/fork shared dependencies, reversible complete-set quarantine and required-key retention hazard")
PY
# Rotate the complete real descendant set to a separately held new key.
# Independently recover the rotated WAL and compare the base plaintext
# digest; never discard the original set or its recovery key.
old_keyring="$GNUPGHOME"
mkdir -m 700 "$work/rotation-secret" "$work/rotation-public" "$work/rotation-custody"
gpg --homedir "$work/rotation-secret" --batch --pinentry-mode loopback --passphrase '' \
  --quick-generate-key "Synthetic rotated chain <rotated@example.test>" rsa2048 encr 1d >/dev/null 2>&1
new_recipient=$(gpg --homedir "$work/rotation-secret" --batch --with-colons --list-keys | awk -F: '$1=="fpr"{print $10;exit}')
gpg --homedir "$work/rotation-secret" --batch --export "$new_recipient" |
  gpg --homedir "$work/rotation-public" --batch --import >/dev/null 2>&1
rotated="$work/rotation-custody/recovery"
rotation_receipt=$(python3 -m scripts.recovery_rotation "$fork_set" "$rotated" --expected-sha256 "$fork_digest" \
  --old-keyring "$old_keyring" --new-public-keyring "$work/rotation-public" --new-recipient "$new_recipient" --confirm-approved-rotation)
rotated_digest=$(python3 -c 'import json,sys; print(json.load(sys.stdin)["rotated_sha256"])' <<< "$rotation_receipt")
[[ "$(python3 -m scripts.recovery_rotation "$fork_set" "$rotated" --expected-sha256 "$fork_digest" \
  --old-keyring "$old_keyring" --new-public-keyring "$work/rotation-public" --new-recipient "$new_recipient" --confirm-approved-rotation)" == "$rotation_receipt" ]]
if gpg --homedir "$old_keyring" --batch --decrypt "$rotated/base.gpg" >/dev/null 2>&1; then
  echo "Unexpected old-key decryption of rotated chain" >&2; exit 1
fi
GNUPGHOME="$work/rotation-secret" python3 -m scripts.recovery_chain restore-wal "$rotated" "$work/rotated-wal" --expected-sha256 "$rotated_digest"
diff -qr "$work/fork-wal" "$work/rotated-wal" >/dev/null
old_plain=$(gpg --homedir "$old_keyring" --batch --decrypt "$fork_set/base.gpg" 2>/dev/null | sha256sum | cut -d' ' -f1)
new_plain=$(gpg --homedir "$work/rotation-secret" --batch --decrypt "$rotated/base.gpg" 2>/dev/null | sha256sum | cut -d' ' -f1)
[[ "$old_plain" == "$new_plain" ]]
python3 -m scripts.recovery_chain verify "$fork_set" --expected-sha256 "$fork_digest" >/dev/null
echo "PASS: complete real descendant recovery set rotated to independent new key; old-key rejection, identical decrypted base and WAL, immutable replay, original rollback set retained"
# Independent replacement-only rehearsal: replicate rotated ciphertext,
# then destroy ONLY the disposable prior databases, original test keys and
# original custody copies. The replacement recovery key is imported into a
# fresh independent keyring before removing the generating keyring.
mkdir -m 700 "$work/rotation-offsite" "$work/replacement-only"
python3 -m scripts.recovery_chain replicate "$rotated" "$work/rotation-offsite/recovery" --expected-sha256 "$rotated_digest" --confirm-approved-target --confirm-disposable >/dev/null
gpg --homedir "$work/rotation-secret" --batch --pinentry-mode loopback --passphrase '' --export-secret-keys "$new_recipient" |
  gpg --homedir "$work/replacement-only" --batch --import >/dev/null 2>&1
rotated_loss_epoch=$(date +%s)
gpgconf --homedir "$work/rotation-secret" --kill gpg-agent || true
gpgconf --homedir "$old_keyring" --kill gpg-agent || true
gpgconf --homedir "$work/gnupg" --kill gpg-agent || true
docker rm -f "$forktarget" "$posttarget" >/dev/null
docker volume rm "$forkvol" "$postvol" >/dev/null
rm -rf -- "$work/rotation-secret" "$work/rotation-custody" "$work/gnupg" "$old_keyring" "$work/offsite" "$work/second" "$work/fork-offsite" "$work/fork-second" "$work/post-offsite" "$work/fork-wal" "$work/post-wal" "$work/rotated-wal"
export GNUPGHOME="$work/replacement-only"
if gpg --batch --list-secret-keys "$recipient" >/dev/null 2>&1; then
  echo "Original key unexpectedly available to replacement custodian" >&2; exit 1
fi
rotated_started=$(date +%s)
restore_selected "$work/rotation-offsite/recovery" "$rotated_digest" "$rotatedvol" "$rotatedtarget" "$work/replacement-wal"
rotated_completed=$(date +%s)
echo "PASS: independently held replacement key alone restored and promoted complete rotated descendant chain after original synthetic source volumes, keys and ciphertext loss; elapsed_seconds=$((rotated_completed-rotated_started)); original_selected_target_age_at_source_stop_seconds=$((fork_loss-fork_epoch))"
echo "SYNTHETIC POSTGRES RECOVERY OBJECTIVES $(python3 -m scripts.recovery_objectives --scope synthetic --last-verified-epoch "$fork_epoch" --loss-epoch "$rotated_loss_epoch" --restored-epoch "$rotated_completed")"
# Independent key availability is an actual decrypt-all check, not a list of
# fingerprints. Verify it after replacement-only full restoration and
# publish a secret-free failure using the public-only keyring.
mkdir -m 700 "$work/replacement-second" "$work/replacement-health"
python3 -m scripts.recovery_chain replicate "$work/rotation-offsite/recovery" "$work/replacement-second/recovery" --expected-sha256 "$rotated_digest" --confirm-approved-target --confirm-disposable >/dev/null
python3 - "$work/rotation-offsite/recovery" "$work/replacement-second/recovery" "$work/replacement-health" "$rotated_digest" "$GNUPGHOME" "$work/rotation-public" "$fork_epoch" "$rotated_loss_epoch" "$rotated_completed" <<'PY'
import sys
from pathlib import Path
from scripts.recovery_chain import write_private
from scripts.recovery_health import publish
primary, secondary, health, digest, keyring, public = sys.argv[1:7]
point, loss, completed = map(int, sys.argv[7:])
root = Path(health)
evidence = root / "rehearsal.json"
write_private(evidence, {"version": 2, "catalog_sha256": digest, "scope": "synthetic",
                         "status": "passed", "last_verified_epoch": point,
                         "loss_epoch": loss, "restored_epoch": completed})
options = {"maximum_rehearsal_age": 3600, "require_distinct_device": False,
           "require_measured_rehearsal": True, "allow_synthetic": True}
verified = publish(root / "health.json", primary, secondary, digest, evidence, keyring=keyring, **options)
assert verified["key_usability"] == "verified"
assert verified["rehearsal"] == "passed" and verified["rehearsal_scope"] == "synthetic"
failed = publish(root / "health.json", primary, secondary, digest, evidence, keyring=public, **options)
assert failed["key_usability"] == "failed" and failed["integrity"] == "verified"
print("PASS: actual independent replacement-key decrypt-all health check and public-only key failure detected")
PY
gpgconf --homedir "$work/rotation-public" --kill gpg-agent || true
