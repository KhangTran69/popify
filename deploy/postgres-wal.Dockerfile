# Optional WAL archiver image. No recovery key is included.
FROM postgres:16-alpine
RUN apk add --no-cache python3 gnupg
WORKDIR /opt/popify
COPY scripts/archive_custody.py scripts/archive_lifecycle.py scripts/local_evidence.py scripts/physical_capture.py scripts/wal_archive.py /opt/popify/scripts/
ENV PYTHONPATH=/opt/popify
