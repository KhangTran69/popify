#!/usr/bin/env bash
# Real PostgreSQL archiver, synthetic data, isolated network and volumes only.
set -euo pipefail
[[ "${CI:-}" == true && "${POPIFY_CONFIRM_DISPOSABLE:-}" == 1 ]]
umask 077
work=$(mktemp -d)
prefix="popify-ci-wal-$(basename "$work" | tr -cd 'a-zA-Z0-9' | tr 'A-Z' 'a-z')"
image="$prefix:ci"
container="$prefix-db"
volume="$prefix-custody"
data="$prefix-data"
export GNUPGHOME="$work/gnupg"
mkdir -m 700 "$GNUPGHOME"
cleanup() {
  docker rm -f "$container" >/dev/null 2>&1 || true
  docker volume rm "$volume" "$data" >/dev/null 2>&1 || true
  docker image rm "$image" >/dev/null 2>&1 || true
  gpgconf --kill gpg-agent || true
  rm -rf -- "$work"
}
trap cleanup EXIT
gpg --batch --pinentry-mode loopback --passphrase '' --quick-generate-key "Synthetic WAL recovery <wal@example.test>" rsa2048 encr 1d >/dev/null 2>&1
recipient=$(gpg --batch --with-colons --list-keys | awk -F: '$1=="fpr"{print $10;exit}')
source scripts/verify_recovery_keyring.sh
prepare_backup_keyring "$work" "$recipient"
docker build -q -f deploy/postgres-wal.Dockerfile -t "$image" . >/dev/null
docker volume create "$volume" >/dev/null
docker volume create "$data" >/dev/null
docker run --rm -i --network none --mount "type=volume,source=$volume,target=/custody" \
  --entrypoint sh "$image" -ec 'mkdir -m 700 /custody/keyring; chown -R postgres:postgres /custody; chmod 700 /custody; su-exec postgres gpg --homedir /custody/keyring --batch --import' < "$work/synthetic-public-key.gpg" >/dev/null 2>&1
# Missing destination forces a real archive_command failure before recovery.
docker run -d --name "$container" --network none -e POSTGRES_HOST_AUTH_METHOD=trust \
  -e POSTGRES_DB=commerceops -e CI=true -e POPIFY_CONFIRM_DISPOSABLE=1 \
  -e GNUPGHOME=/custody/keyring -e "WAL_RECIPIENT=$recipient" \
  --mount "type=volume,source=$volume,target=/custody" \
  --mount "type=volume,source=$data,target=/var/lib/postgresql/data" "$image" \
  postgres -c wal_level=replica -c archive_mode=on -c archive_timeout=60 \
  -c 'archive_command=python3 -m scripts.wal_archive archive "%p" "%f" /custody/wal "$WAL_RECIPIENT" --confirm-disposable' >/dev/null
sql() { docker exec -i -u postgres "$container" psql -X -U postgres -d commerceops -v ON_ERROR_STOP=1 "$@"; }
# Use the actual monitor query and classification against this isolated cluster.
wal_status_query=$(python3 -c 'from scripts.wal_health import WAL_STATUS_SQL; print(WAL_STATUS_SQL)')
wal_codes() {
  local row
  row=$(sql -Atc "$wal_status_query")
  python3 -c '
import sys
from decimal import Decimal
from scripts.wal_health import archive_conditions
enabled, failed, age = sys.argv[1].split("|")
assert enabled in ("t", "f") and failed in ("t", "f")
print(",".join(archive_conditions(enabled == "t", failed == "t", Decimal(age) if age else None, 900)))
' "$row"
}
for ((i=0; i<90; i++)); do
  if docker exec "$container" sh -ec 'test "$(cat /proc/1/comm)" = postgres && pg_isready -q -U postgres -d commerceops' 2>/dev/null; then break; fi
  sleep 1
done
sql -c 'CREATE TABLE synthetic_wal (id integer PRIMARY KEY); INSERT INTO synthetic_wal VALUES (1)' >/dev/null
segment=$(sql -Atc 'SELECT pg_walfile_name(pg_current_wal_insert_lsn())')
[[ "$segment" =~ ^[0-9A-F]{24}$ ]]
sql -c 'SELECT pg_switch_wal()' >/dev/null
for ((i=0; i<90; i++)); do
  if [[ "$(sql -Atc 'SELECT failed_count > 0 FROM pg_stat_archiver')" == t ]]; then break; fi
  sleep 1
done
[[ "$(sql -Atc 'SELECT failed_count > 0 FROM pg_stat_archiver')" == t ]]
[[ "$(wal_codes)" == wal_archive_failed,wal_archive_stale ]]
started=$(date +%s)
docker exec -u postgres "$container" mkdir -m 700 /custody/wal
for ((i=0; i<120; i++)); do
  if docker exec -u postgres "$container" test -s "/custody/wal/$segment/receipt.json" &&
     [[ "$(sql -Atc "SELECT count(*) FROM pg_stat_archiver WHERE last_archived_wal >= '$segment'")" == 1 ]] &&
     [[ -z "$(wal_codes)" ]]; then break; fi
  sleep 1
done
[[ "$(sql -Atc "SELECT count(*) FROM pg_stat_archiver WHERE last_archived_wal >= '$segment'")" == 1 ]]
[[ -z "$(wal_codes)" ]]
docker exec -u postgres "$container" test -s "/custody/wal/$segment/segment.gpg"
# Copy only ciphertext and its private receipt to the independent CI custodian.
mkdir -m 700 "$work/wal" "$work/wal/$segment"
for file in segment.gpg receipt.json; do
  docker exec -u postgres "$container" cat "/custody/wal/$segment/$file" > "$work/wal/$segment/$file"
done
digest=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["ciphertext"]["sha256"])' "$work/wal/$segment/receipt.json")
prepare_recovery_keyring "$work" "$recipient" "$work/wal/$segment/segment.gpg"
mkdir -m 700 "$work/restored"
python3 -m scripts.wal_archive restore "$work/wal" "$segment" "$work/restored/$segment" --expected-sha256 "$digest"
test -s "$work/restored/$segment"
echo "PASS: actual PostgreSQL archive failure recovered to encrypted custody, independent recovery key decrypted verified WAL; elapsed_seconds=$(($(date +%s)-started))"
