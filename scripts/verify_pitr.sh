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
export GNUPGHOME="$work/gnupg"
mkdir -m 700 "$GNUPGHOME"
cleanup() {
  docker rm -f "$source" "$target" >/dev/null 2>&1 || true
  docker volume rm "$sourcevol" "$stagevol" "$restorevol" >/dev/null 2>&1 || true
  gpgconf --kill gpg-agent || true
  rm -rf -- "$work"
}
trap cleanup EXIT
image=postgres:16-alpine
docker pull "$image" >/dev/null
image=$(docker image inspect --format '{{.Id}}' "$image")
for vol in "$sourcevol" "$stagevol" "$restorevol"; do
  docker volume create "$vol" >/dev/null
done
docker run --rm --network none --mount "type=volume,source=$stagevol,target=/recovery" \
  --entrypoint sh "$image" -ec 'mkdir -p /recovery/base /recovery/wal; chown -R postgres:postgres /recovery; chmod 700 /recovery /recovery/base /recovery/wal'
# Trust authentication is restricted to this network-none synthetic container.
docker run -d --name "$source" --network none -e POSTGRES_HOST_AUTH_METHOD=trust \
  -e POSTGRES_DB=commerceops --mount "type=volume,source=$sourcevol,target=/var/lib/postgresql/data" \
  --mount "type=volume,source=$stagevol,target=/recovery" "$image" \
  postgres -c wal_level=replica -c archive_mode=on \
  -c 'archive_command=if test -e /recovery/wal/%f; then cmp -s %p /recovery/wal/%f; else cp %p /recovery/wal/.%f.tmp && sync && mv /recovery/wal/.%f.tmp /recovery/wal/%f; fi' >/dev/null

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
# Commit evidence after the base backup, then create the explicit recovery target.
sql "$source" <<'SQL' >/dev/null
INSERT INTO deliveries(webhook_id,topic,shop_domain,received_at,status,payload)
VALUES ('pitr-at-target','orders/create','synthetic.myshopify.com',now(),'received','{}');
INSERT INTO audit_events(correlation_id,entity_type,entity_id,event,actor,details,created_at)
SELECT 'synthetic-pitr','delivery',id,'received','synthetic','{}',now()
FROM deliveries WHERE webhook_id='pitr-at-target';
SQL
sql "$source" -c "SELECT pg_create_restore_point('popify_ci_target')" >/dev/null
sql "$source" <<'SQL' >/dev/null
DELETE FROM deliveries WHERE webhook_id='pitr-before';
INSERT INTO deliveries(webhook_id,topic,shop_domain,received_at,status,payload)
VALUES ('pitr-after-target','orders/create','synthetic.myshopify.com',now(),'received','{}');
SQL
segment=$(sql "$source" -Atc 'SELECT pg_walfile_name(pg_current_wal_insert_lsn())')
[[ "$segment" =~ ^[0-9A-F]{24}$ ]]
sql "$source" -c 'SELECT pg_switch_wal()' >/dev/null
for ((i=0; i<90; i++)); do
  if docker exec "$source" test -s "/recovery/wal/$segment"; then break; fi
  sleep 1
done
docker exec "$source" test -s "/recovery/wal/$segment"
# The archiver marks completion only after the archive command has succeeded.
for ((i=0; i<90; i++)); do
  if [[ "$(sql "$source" -Atc "SELECT count(*) FROM pg_stat_archiver WHERE last_archived_wal >= '$segment'")" == 1 ]]; then break; fi
  sleep 1
done
[[ "$(sql "$source" -Atc "SELECT count(*) FROM pg_stat_archiver WHERE last_archived_wal >= '$segment'")" == 1 ]]
[[ "$(sql "$source" -Atc "SELECT string_agg(webhook_id,',' ORDER BY webhook_id) FROM deliveries")" == pitr-after-target,pitr-at-target ]]
docker stop "$source" >/dev/null

gpg --batch --pinentry-mode loopback --passphrase '' --quick-generate-key "PoPify CI PITR <pitr@example.test>" rsa2048 encr 1d >/dev/null 2>&1
recipient=$(gpg --batch --with-colons --list-keys | awk -F: '$1=="fpr"{print $10;exit}')
source scripts/verify_recovery_keyring.sh
prepare_backup_keyring "$work" "$recipient"
docker run --rm --network none --mount "type=volume,source=$stagevol,target=/recovery,readonly" \
  --entrypoint sh "$image" -ec 'tar -C /recovery -cf - base wal' |
  gpg --batch --yes --trust-model always --recipient "$recipient" --encrypt --output "$work/pitr.gpg"
source scripts/verify_offsite_copy.sh
recovered=$(verify_offsite_copy "$work/pitr.gpg" "$work")
# Simulate complete loss of the source data and plaintext staging volumes.
docker rm "$source" >/dev/null
docker volume rm "$sourcevol" "$stagevol" >/dev/null
started=$(date +%s)
prepare_recovery_keyring "$work" "$recipient" "$recovered"
gpg --batch --decrypt "$recovered" |
  docker run --rm -i --network none --mount "type=volume,source=$restorevol,target=/restore" \
    --entrypoint sh "$image" -ec 'tar -C /restore -xf -; chown -R postgres:postgres /restore; chmod 700 /restore /restore/base /restore/wal'
docker run --rm --network none --user postgres --mount "type=volume,source=$restorevol,target=/restore,readonly" \
  --entrypoint pg_verifybackup "$image" /restore/base >/dev/null
docker run --rm -i --network none --user postgres --mount "type=volume,source=$restorevol,target=/restore" \
  --entrypoint sh "$image" -ec 'cat >> /restore/base/postgresql.auto.conf; touch /restore/base/recovery.signal' <<'CONF'
archive_mode = off
restore_command = 'cp /var/lib/postgresql/data/wal/%f %p'
recovery_target_name = 'popify_ci_target'
recovery_target_action = 'promote'
recovery_target_timeline = 'current'
CONF
docker run -d --name "$target" --network none -e PGDATA=/var/lib/postgresql/data/base \
  --mount "type=volume,source=$restorevol,target=/var/lib/postgresql/data" "$image" >/dev/null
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
echo "PASS: PostgreSQL 16 encrypted base and archived WAL restored to named target after source volume loss; post-target change absent; authentication revoked; elapsed_seconds=$(($(date +%s)-started))"
