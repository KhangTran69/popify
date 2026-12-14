"""Read-only PostgreSQL archive health conditions shared with the disposable drill."""

WAL_STATUS_SQL = """
SELECT current_setting('archive_mode') IN ('on', 'always'),
       last_failed_time IS NOT NULL AND
           (last_archived_time IS NULL OR last_failed_time > last_archived_time),
       EXTRACT(EPOCH FROM (now() - last_archived_time))
FROM pg_stat_archiver
"""


def archive_conditions(enabled, failed, age, maximum_age):
    """Failure and stale custody are independent conditions, not alternatives."""
    if not enabled:
        return ("wal_archive_unavailable",)
    codes = []
    if failed:
        codes.append("wal_archive_failed")
    if age is None or age < 0 or age > maximum_age:
        codes.append("wal_archive_stale")
    return tuple(codes)
