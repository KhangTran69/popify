#!/usr/bin/env bash
# Sourced only by the disposable CI Compose recovery exercise. No production access.
# Never emit ciphertext, paths or keys in a failed phase diagnostic.
stack_checked() {
  local phase="$1" result
  shift
  if ! result=$("$@"); then
    printf 'FAIL: synthetic full-stack phase %s failed closed\n' "$phase" >&2
    return 2
  fi
  if [[ -z "$result" ]]; then
    printf 'FAIL: synthetic full-stack phase %s returned no evidence\n' "$phase" >&2
    return 2
  fi
  printf '%s\n' "$result"
}
stack_sql() {
  docker compose -f docker-compose.yml -f "$work/physical.yml" exec -T -u postgres db \
    psql -X -U commerceops -d commerceops -v ON_ERROR_STOP=1 "$@"
}
stack_restore_sql() {
  docker exec -i -u postgres "$stack_instance" psql -X -U commerceops -d commerceops -v ON_ERROR_STOP=1 "$@"
}
stack_capture() {
  [[ "${CI:-}" == true && "${POPIFY_CONFIRM_DISPOSABLE:-}" == 1 ]]
  # Require the exact disposable configuration before any destructive action.
  grep -qx 'POPIFY_ENV=development' .env
  grep -qx 'LLM_MODE=mock' .env
  grep -qx 'SHOPIFY_ADMIN_TOKEN=' .env
  grep -qx 'OPENAI_API_KEY=' .env
  grep -qx 'POSTGRES_USER=commerceops' .env
  grep -qx 'POSTGRES_DB=commerceops' .env
  stack_db_id=$(docker compose ps -q db)
  stack_source=$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql/data"}}{{.Name}}{{end}}{{end}}' "$stack_db_id")
  stack_project=$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "$stack_db_id")
  [[ -n "$stack_source" && -n "$stack_project" ]]
  [[ "$(docker volume inspect --format '{{index .Labels "com.docker.compose.volume"}}' "$stack_source")" == commerceops_pg ]]
  [[ "$(docker volume inspect --format '{{index .Labels "com.docker.compose.project"}}' "$stack_source")" == "$stack_project" ]]
  stack_suffix=$(basename "$work" | tr -cd 'a-zA-Z0-9' | tr 'A-Z' 'a-z')
  stack_archive="popify-ci-stack-archive-$stack_suffix"
  stack_volume="popify-ci-stack-db-$stack_suffix"
  stack_instance="popify-ci-stack-restore-$stack_suffix"
  stack_image="popify-ci-stack-wal-$stack_suffix:ci"
  docker build -q -f deploy/postgres-wal.Dockerfile -t "$stack_image" . >/dev/null
  docker volume create "$stack_archive" >/dev/null
  docker run --rm --network none --mount "type=volume,source=$stack_archive,target=/custody" \
    --entrypoint sh "$stack_image" -ec 'mkdir -p /custody/wal /custody/keyring; chown -R postgres:postgres /custody; chmod 700 /custody /custody/wal /custody/keyring'
  gpg --batch --export "$recipient" | docker run --rm -i --network none --mount "type=volume,source=$stack_archive,target=/custody" \
    --entrypoint sh "$stack_image" -ec 'su-exec postgres gpg --homedir /custody/keyring --batch --import' >/dev/null 2>&1
  # Stop API before physical capture, then queue only the controlled SQL marker
  # after the base; no application writes can race the selected target.
  docker compose stop api db
  cat > "$work/physical.yml" <<EOF
services:
  db:
    image: $stack_image
    environment:
      CI: "true"
      POPIFY_CONFIRM_DISPOSABLE: "1"
      GNUPGHOME: /custody/keyring
    volumes:
      - physical_archive:/custody
    command:
      - postgres
      - -c
      - wal_level=replica
      - -c
      - archive_mode=on
      - -c
      - archive_timeout=60
      - -c
      - 'archive_command=python3 -m scripts.wal_archive archive "%p" "%f" /custody/wal $recipient --confirm-disposable'
volumes:
  physical_archive:
    external: true
    name: $stack_archive
EOF
  docker compose -f docker-compose.yml -f "$work/physical.yml" up -d --no-deps --force-recreate --wait --wait-timeout 120 db
  stack_cluster=$(stack_sql -Atc 'SELECT system_identifier FROM pg_control_system()')
  stack_segment_size=$(stack_sql -Atc "SELECT pg_size_bytes(current_setting('wal_segment_size'))")
  docker compose -f docker-compose.yml -f "$work/physical.yml" exec -T -u postgres db \
    python3 -m scripts.physical_capture /custody/base --expected-cluster "$stack_cluster" --user commerceops --database commerceops
  docker compose -f docker-compose.yml -f "$work/physical.yml" exec -T -u postgres db pg_verifybackup /custody/base >/dev/null
  docker compose -f docker-compose.yml -f "$work/physical.yml" exec -T -u postgres db cat /custody/base/backup_manifest > "$work/stack-manifest"
  # Move beyond the completed backup's WAL boundary before selecting the
  # exact post-base target. Both sides must be archived before a set is sealed.
  stack_sql -c 'SELECT pg_switch_wal()' >/dev/null
  stack_sql -c 'CREATE TABLE ci_stack_recovery_marker (id integer PRIMARY KEY); INSERT INTO ci_stack_recovery_marker VALUES (1)' >/dev/null
  stack_target_epoch=$(date +%s)
  stack_lsn=$(stack_sql -Atc "SELECT pg_create_restore_point('popify_stack_target')")
  stack_sql -c 'INSERT INTO ci_stack_recovery_marker VALUES (2); SELECT pg_switch_wal()' >/dev/null
  mkdir -m 700 "$work/stack-original" "$work/stack-local" "$work/stack-local/wal"
  names=$(stack_checked "post-base-wal-range" python3 -m scripts.recovery_chain names "$work/stack-manifest" --target-lsn "$stack_lsn" --segment-size "$stack_segment_size")
  # Docker exec attaches stdin even with -T. Feeding it the live read-loop
  # stream consumed subsequent WAL names and silently produced incomplete sets.
  # Materialize the validated list first, and explicitly close each child's stdin.
  mapfile -t stack_wal_names <<< "$names"
  [[ "${#stack_wal_names[@]}" -gt 0 ]]
  for name in "${stack_wal_names[@]}"; do
    [[ "$name" =~ ^[0-9A-F]{24}$ ]]
    found=0
    for ((i=0; i<90; i++)); do
      if docker compose -f docker-compose.yml -f "$work/physical.yml" exec -T -u postgres db test -s "/custody/wal/$name/receipt.json" </dev/null; then
        found=1
        break
      fi
      sleep 1
    done
    [[ "$found" == 1 ]]
    mkdir -m 700 "$work/stack-local/wal/$name"
    for file in segment.gpg receipt.json; do
      docker compose -f docker-compose.yml -f "$work/physical.yml" exec -T -u postgres db cat "/custody/wal/$name/$file" </dev/null > "$work/stack-local/wal/$name/$file"
    done
    # Do not rely on a successful transfer alone: verify every copied entry
    # before sealing, using the same strict custody verifier as production.
    python3 - "$work/stack-local/wal" "$name" <<'PY'
import sys
from pathlib import Path
from scripts.wal_archive import inspect_entry
try:
    inspect_entry(Path(sys.argv[1]), sys.argv[2])
except (OSError, ValueError):
    raise SystemExit("FAIL: encrypted WAL custody entry unavailable; preserve all copies")
PY
  done
  docker compose -f docker-compose.yml -f "$work/physical.yml" exec -T -u postgres db tar -C /custody -cf - base |
    gpg --batch --yes --trust-model always --recipient "$recipient" --encrypt --output "$work/stack-original/base.gpg"
  python3 -m scripts.archive_custody copy "$work/stack-original/base.gpg" "$work/stack-local" --confirm-approved-target --confirm-disposable >/dev/null
  stack_digest=$(stack_checked "postgres-catalog-seal" python3 -m scripts.recovery_chain seal "$work/stack-local" "$work/stack-manifest" --cluster "$stack_cluster" \
    --target popify_stack_target --target-lsn "$stack_lsn" --segment-size "$stack_segment_size" --base-recipient "$recipient" --diagnose-disposable)
  # Capture the independently required application configuration as ciphertext.
  stack_config_digest=$(sha256sum .env | cut -d' ' -f1)
  gpg --batch --yes --trust-model always --recipient "$recipient" --encrypt --output "$work/stack-original/config.gpg" .env
  mkdir -m 700 "$work/config-local"
  config_receipt=$(stack_checked "configuration-custody" python3 -m scripts.archive_custody copy "$work/stack-original/config.gpg" "$work/config-local" --confirm-approved-target --confirm-disposable)
  config_cipher_digest=$(python3 -c 'import json,sys;print(json.load(sys.stdin)["sha256"])' <<< "$config_receipt")
}
stack_rotate_and_lose() {
  mkdir -m 700 "$work/stack-rotation" "$work/stack-offsite" "$work/config-rotation" "$work/stack-offsite/configuration" "$work/stack-offsite/n8n"
  stack_rotation=$(python3 -m scripts.recovery_rotation "$work/stack-local" "$work/stack-rotation/recovery" --expected-sha256 "$stack_digest" \
    --old-keyring "$old_keyring" --new-public-keyring "$work/new-public" --new-recipient "$new_recipient" --confirm-approved-rotation)
  stack_replacement_digest=$(python3 -c 'import json,sys;print(json.load(sys.stdin)["rotated_sha256"])' <<< "$stack_rotation")
  python3 -m scripts.recovery_chain replicate "$work/stack-rotation/recovery" "$work/stack-offsite/postgres" --expected-sha256 "$stack_replacement_digest" --confirm-approved-target --confirm-disposable >/dev/null
  config_rotation=$(python3 -m scripts.archive_lifecycle rotate "$work/config-local/config.gpg" "$work/config-rotation" configuration \
    --expected-sha256 "$config_cipher_digest" --old-keyring "$old_keyring" --new-public-keyring "$work/new-public" --new-recipient "$new_recipient" --confirm-approved-rotation)
  config_replacement_digest=$(python3 -c 'import json,sys;print(json.load(sys.stdin)["rotated_sha256"])' <<< "$config_rotation")
  python3 -m scripts.archive_custody copy "$work/config-rotation/configuration/rotated.gpg" "$work/stack-offsite/configuration" --confirm-approved-target --confirm-disposable >/dev/null
  python3 -m scripts.archive_custody verify "$work/stack-offsite/configuration/rotated.gpg" --expected-sha256 "$config_replacement_digest" >/dev/null
  python3 -m scripts.archive_custody copy "$replacement" "$work/stack-offsite/n8n" --confirm-approved-target --confirm-disposable >/dev/null
  stack_set_digest=$(stack_checked "full-stack-catalog-seal" python3 -m scripts.stack_recovery seal "$work/stack-offsite" --postgres-sha256 "$stack_replacement_digest" \
    --n8n-sha256 "$new_digest" --configuration-sha256 "$config_replacement_digest" --recipient "$new_recipient")
  python3 -m scripts.stack_recovery verify "$work/stack-offsite" --expected-sha256 "$stack_set_digest" >/dev/null
  # Simulate one unavailable component before source loss; the entire
  # generation must be refused, even with valid PostgreSQL ciphertext.
  mv "$work/stack-offsite/n8n" "$work/temporary-n8n"
  if python3 -m scripts.stack_recovery verify "$work/stack-offsite" --expected-sha256 "$stack_set_digest" >/dev/null; then
    echo "Incomplete full-stack generation unexpectedly accepted" >&2; exit 1
  fi
  mv "$work/temporary-n8n" "$work/stack-offsite/n8n"
  python3 -m scripts.stack_recovery verify "$work/stack-offsite" --expected-sha256 "$stack_set_digest" >/dev/null
  replacement="$work/stack-offsite/n8n/rotated.gpg"
  rm -rf -- "$work/replacement-offsite"
  # Check actual decryption of every component using the replacement-only key
  # while the synthetic original remains available for recovery.
  python3 -m scripts.stack_recovery verify-keys "$work/stack-offsite" --expected-sha256 "$stack_set_digest" --recovery-keyring "$work/replacement-only" --confirm-isolated-custodian >/dev/null
  # Before any synthetic loss, verify complete replacement set and config.
  if gpg --batch --decrypt "$work/stack-offsite/postgres/base.gpg" >/dev/null 2>&1; then
    echo "Original key unexpectedly decrypts replacement physical base" >&2; exit 1
  fi
  docker compose -f docker-compose.yml -f "$work/physical.yml" stop db
  docker compose -f docker-compose.yml -f "$work/physical.yml" rm -f db >/dev/null
  docker volume rm "$stack_source" "$stack_archive" >/dev/null
  stack_loss_epoch=$(date +%s)
  rm -rf -- "$work/stack-original" "$work/stack-local" "$work/stack-rotation" "$work/stack-manifest" "$work/config-local" "$work/config-rotation"
}
stack_restore() {
  stack_recovery_started=$(date +%s)
  python3 -m scripts.stack_recovery verify "$work/stack-offsite" --expected-sha256 "$stack_set_digest" >/dev/null
  # Check the same key after original keyrings and source volumes are gone.
  python3 -m scripts.stack_recovery verify-keys "$work/stack-offsite" --expected-sha256 "$stack_set_digest" --recovery-keyring "$work/replacement-only" --confirm-isolated-custodian >/dev/null
  # Restore configuration without leaving partial bytes in the active .env.
  python3 -m scripts.archive_custody verify "$work/stack-offsite/configuration/rotated.gpg" --expected-sha256 "$config_replacement_digest" >/dev/null
  gpg --batch --decrypt "$work/stack-offsite/configuration/rotated.gpg" > "$work/restored.env"
  [[ "$(sha256sum "$work/restored.env" | cut -d' ' -f1)" == "$stack_config_digest" ]]
  mv "$work/restored.env" .env
  chmod 600 .env
  set="$work/stack-offsite/postgres"
  python3 -m scripts.recovery_chain restore-wal "$set" "$work/stack-wal" --expected-sha256 "$stack_replacement_digest"
  docker volume create "$stack_volume" >/dev/null
  gpg --batch --decrypt "$set/base.gpg" | docker run --rm -i --network none --mount "type=volume,source=$stack_volume,target=/restore" \
    --entrypoint sh "$stack_image" -ec 'tar -C /restore -xf -; mkdir -m 700 /restore/wal; chown -R postgres:postgres /restore; chmod 700 /restore /restore/base'
  tar -C "$work/stack-wal" -cf - . | docker run --rm -i --network none --mount "type=volume,source=$stack_volume,target=/restore" \
    --entrypoint sh "$stack_image" -ec 'tar -C /restore/wal -xf -; chown -R postgres:postgres /restore/wal'
  expected=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["base_manifest_sha256"])' "$set/catalog.json")
  actual=$(docker run --rm --network none --mount "type=volume,source=$stack_volume,target=/restore,readonly" \
    --entrypoint sha256sum "$stack_image" /restore/base/backup_manifest | cut -d' ' -f1)
  [[ "$expected" == "$actual" ]]
  docker run --rm --network none --user postgres --mount "type=volume,source=$stack_volume,target=/restore,readonly" \
    --entrypoint pg_verifybackup "$stack_image" /restore/base >/dev/null
  actual_cluster=$(docker run --rm --network none --user postgres -e LC_ALL=C --mount "type=volume,source=$stack_volume,target=/restore,readonly" \
    --entrypoint pg_controldata "$stack_image" /restore/base | awk -F: '/Database system identifier/{gsub(/ /,"",$2);print $2}')
  [[ "$actual_cluster" == "$stack_cluster" ]]
  {
    printf "%s\n" "archive_mode = off" "restore_command = 'cp /var/lib/postgresql/data/wal/%f %p'"
    python3 -m scripts.recovery_chain target-settings "$set" --expected-sha256 "$stack_replacement_digest"
  } | docker run --rm -i --network none --user postgres --mount "type=volume,source=$stack_volume,target=/restore" \
    --entrypoint sh "$stack_image" -ec 'cat > /restore/base/postgresql.auto.conf; touch /restore/base/recovery.signal'
  docker run -d --name "$stack_instance" --network none -e PGDATA=/var/lib/postgresql/data/base \
    --mount "type=volume,source=$stack_volume,target=/var/lib/postgresql/data" "$stack_image" >/dev/null
  for ((i=0; i<90; i++)); do
    if [[ "$(stack_restore_sql -Atc 'SELECT pg_get_wal_replay_pause_state()' 2>/dev/null || true)" == paused ]]; then break; fi
    sleep 1
  done
  [[ "$(stack_restore_sql -Atc 'SELECT pg_get_wal_replay_pause_state()')" == paused ]]
  [[ "$(stack_restore_sql -Atc "SELECT pg_last_wal_replay_lsn() = '$stack_lsn'::pg_lsn")" == t ]]
  [[ "$(stack_restore_sql -Atc 'SELECT system_identifier FROM pg_control_system()')" == "$stack_cluster" ]]
  [[ "$(stack_restore_sql -Atc 'SELECT string_agg(id::text,chr(44) ORDER BY id) FROM ci_stack_recovery_marker')" == 1 ]]
  [[ "$(stack_restore_sql -Atc "SELECT count(*) FROM deliveries WHERE webhook_id='ci-n8n-restored-volume' AND status='received'")" == 1 ]]
  [[ "$(stack_restore_sql -Atc "SELECT count(*) FROM support_cases WHERE request_key LIKE 'ci-n8n-restored-volume-support-%' AND status='queued'")" == 2 ]]
  stack_restore_sql -c 'SELECT pg_wal_replay_resume()' >/dev/null
  for ((i=0; i<90; i++)); do
    if [[ "$(stack_restore_sql -Atc 'SELECT pg_is_in_recovery()' 2>/dev/null || true)" == f ]]; then break; fi
    sleep 1
  done
  [[ "$(stack_restore_sql -Atc 'SELECT pg_is_in_recovery()')" == f ]]
  stack_restore_sql --single-transaction -c 'SELECT pg_advisory_xact_lock(607291041); DELETE FROM operator_sessions; DELETE FROM login_buckets;' >/dev/null
  [[ "$(stack_restore_sql -Atc 'SELECT count(*) FROM operator_sessions')" == 0 ]]
  [[ "$(stack_restore_sql -Atc 'SELECT count(*) FROM login_buckets')" == 0 ]]
  docker rm -f "$stack_instance" >/dev/null
  echo "PASS: full-stack replacement-only physical PostgreSQL restored at exact LSN, post-target write excluded, queued order/support retained, authentication revoked; elapsed_seconds=$(($(date +%s)-stack_recovery_started)); selected_target_age_at_source_stop_seconds=$((stack_loss_epoch-stack_target_epoch))"
}
stack_cleanup() {
  if [[ -n "${stack_instance:-}" ]]; then docker rm -f "$stack_instance" >/dev/null 2>&1 || true; fi
  if [[ -n "${stack_volume:-}" ]]; then docker volume rm "$stack_volume" >/dev/null 2>&1 || true; fi
  if [[ -n "${stack_archive:-}" ]]; then docker volume rm "$stack_archive" >/dev/null 2>&1 || true; fi
  if [[ -n "${stack_image:-}" ]]; then docker image rm "$stack_image" >/dev/null 2>&1 || true; fi
}
