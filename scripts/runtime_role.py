"""Provision or inspect an explicitly selected PostgreSQL runtime login.

Run as the migration owner against a dedicated PoPify database. By default this
only checks permissions; --apply adds missing grants, never revokes privileges,
creates logins, changes passwords, or edits records.
"""

import argparse
import re

from sqlalchemy import text

from app.db import engine
from app.schema import migration_paths

READ = ("SELECT",)
APPEND = ("SELECT", "INSERT")
MUTATE = ("SELECT", "INSERT", "UPDATE")
AUTH = ("SELECT", "INSERT", "UPDATE", "DELETE")
TABLE_GRANTS = {
    "schema_migrations": READ,
    "orders": MUTATE,
    "deliveries": MUTATE,
    "support_cases": MUTATE,
    "approvals": MUTATE,
    "action_executions": MUTATE,
    "operator_accounts": MUTATE,
    "audit_events": APPEND,
    "execution_reconciliations": APPEND,
    "operator_sessions": AUTH,
    "login_buckets": AUTH,
}
SEQUENCES = tuple(
    f"{table}_id_seq"
    for table in TABLE_GRANTS
    if table not in {"schema_migrations", "operator_sessions", "login_buckets"}
)
TABLE_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
COLUMN_PRIVILEGES = {"SELECT", "INSERT", "UPDATE", "REFERENCES"}


def identifier(value):
    # Intentionally accept only simple, explicit identifiers. Never interpolate
    # a password, connection URL, or unrestricted caller input into SQL.
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", value) or value.startswith("pg_"):
        raise ValueError("Use a simple non-system PostgreSQL role or schema name.")
    return '"' + value + '"'


def privilege(connection, function, role_oid, object_oid, permission):
    # Function names come only from the fixed calls below; all arguments are bound.
    return connection.execute(
        text(
            f"SELECT pg_catalog.{function}(CAST(:role AS oid), CAST(:object AS oid), :permission)"
        ),
        {"role": role_oid, "object": object_oid, "permission": permission},
    ).scalar_one()


def inspect_role(connection, role, schema):
    role_info = (
        connection.execute(
            text(
                """
            SELECT oid, rolcanlogin, rolsuper, rolcreaterole, rolcreatedb,
                   rolreplication, rolbypassrls,
                   EXISTS (SELECT 1 FROM pg_auth_members WHERE member = pg_roles.oid) AS member
            FROM pg_roles WHERE rolname = :role
            """
            ),
            {"role": role},
        )
        .mappings()
        .one_or_none()
    )
    if (
        role_info is None
        or not role_info["rolcanlogin"]
        or any(
            role_info[flag]
            for flag in (
                "rolsuper",
                "rolcreaterole",
                "rolcreatedb",
                "rolreplication",
                "rolbypassrls",
                "member",
            )
        )
    ):
        raise RuntimeError(
            "Runtime login must exist, be unprivileged, and have no role memberships."
        )
    role_oid = role_info["oid"]
    database = connection.execute(
        text("SELECT oid, datdba FROM pg_database WHERE datname = current_database()")
    ).one()
    namespace = connection.execute(
        text("SELECT oid, nspowner FROM pg_namespace WHERE nspname = :schema"),
        {"schema": schema},
    ).one_or_none()
    if namespace is None:
        raise RuntimeError("The selected application schema does not exist.")
    if role_oid in (database.datdba, namespace.nspowner):
        raise RuntimeError("Runtime login must not own the database or application schema.")
    if not privilege(connection, "has_database_privilege", role_oid, database.oid, "CONNECT"):
        raise RuntimeError("Runtime login requires separately approved database CONNECT.")
    if any(
        privilege(connection, "has_database_privilege", role_oid, database.oid, permission)
        for permission in ("CREATE", "CONNECT WITH GRANT OPTION")
    ):
        raise RuntimeError("Runtime login has excessive database privileges.")
    if any(
        privilege(connection, "has_schema_privilege", role_oid, namespace.oid, permission)
        for permission in ("CREATE", "USAGE WITH GRANT OPTION")
    ):
        raise RuntimeError("Runtime login has excessive schema privileges.")
    rows = (
        connection.execute(
            text(
                """
            SELECT oid, relname, relkind, relowner FROM pg_class
            WHERE relnamespace = :namespace AND relkind IN ('r', 'p', 'S', 'v', 'm', 'f')
            """
            ),
            {"namespace": namespace.oid},
        )
        .mappings()
        .all()
    )
    inventory = {row["relname"]: row for row in rows}
    expected = {**dict.fromkeys(TABLE_GRANTS, "r"), **dict.fromkeys(SEQUENCES, "S")}
    if {name: row["relkind"] for name, row in inventory.items()} != expected:
        raise RuntimeError("Application object inventory differs from the known grant contract.")
    if (
        any(row["relowner"] == role_oid for row in rows)
        or connection.execute(
            text(
                "SELECT EXISTS (SELECT 1 FROM pg_proc "
                "WHERE pronamespace = :namespace AND proowner = :role)"
            ),
            {"namespace": namespace.oid, "role": role_oid},
        ).scalar_one()
    ):
        raise RuntimeError("Runtime login must not own application tables, sequences or functions.")
    return role_oid, namespace.oid, inventory


def missing_grants(connection, role_oid, inventory):
    missing = []
    for name, required in TABLE_GRANTS.items():
        oid = inventory[name]["oid"]
        absent = []
        for permission in TABLE_PRIVILEGES:
            allowed = permission in required
            granted = privilege(connection, "has_table_privilege", role_oid, oid, permission)
            grantable = privilege(
                connection, "has_table_privilege", role_oid, oid, permission + " WITH GRANT OPTION"
            )
            column_excess = permission in COLUMN_PRIVILEGES and (
                privilege(
                    connection,
                    "has_any_column_privilege",
                    role_oid,
                    oid,
                    permission + " WITH GRANT OPTION",
                )
                or (
                    not allowed
                    and privilege(connection, "has_any_column_privilege", role_oid, oid, permission)
                )
            )
            if grantable or column_excess or (granted and not allowed):
                raise RuntimeError(f"Runtime login has excessive {permission} privilege on {name}.")
            if allowed and not granted:
                absent.append(permission)
        if absent:
            missing.append(("TABLE", name, absent))
    for name in SEQUENCES:
        oid = inventory[name]["oid"]
        for permission in ("SELECT", "UPDATE", "USAGE WITH GRANT OPTION"):
            if privilege(connection, "has_sequence_privilege", role_oid, oid, permission):
                raise RuntimeError(f"Runtime login has excessive sequence privilege on {name}.")
        if not privilege(connection, "has_sequence_privilege", role_oid, oid, "USAGE"):
            missing.append(("SEQUENCE", name, ["USAGE"]))
    return missing


def configure_runtime_role(connection, role, schema, *, apply=False):
    """Inspect or add grants inside the caller's transaction; fail on excess."""
    quoted_role = identifier(role)
    quoted_schema = identifier(schema)
    if role == "public":
        raise ValueError("A dedicated login is required; PUBLIC is not a runtime login.")
    if connection.dialect.name != "postgresql":
        raise RuntimeError("Runtime role verification requires PostgreSQL.")
    connection.exec_driver_sql("SET LOCAL search_path = pg_catalog")
    role_oid, namespace_oid, inventory = inspect_role(connection, role, schema)
    versions = (
        connection.exec_driver_sql(
            f"SELECT version FROM {quoted_schema}.schema_migrations ORDER BY version"
        )
        .scalars()
        .all()
    )
    if versions != [path.name for path in migration_paths()]:
        raise RuntimeError("Apply the current migration bundle before configuring runtime grants.")
    missing = missing_grants(connection, role_oid, inventory)
    schema_usage = privilege(connection, "has_schema_privilege", role_oid, namespace_oid, "USAGE")
    if not apply and (missing or not schema_usage):
        raise RuntimeError("Runtime login is missing required application grants.")
    if apply:
        if not schema_usage:
            connection.exec_driver_sql(f"GRANT USAGE ON SCHEMA {quoted_schema} TO {quoted_role}")
        for kind, name, permissions in missing:
            connection.exec_driver_sql(
                f"GRANT {', '.join(permissions)} ON {kind} "
                f"{quoted_schema}.{identifier(name)} TO {quoted_role}"
            )
        if missing_grants(connection, role_oid, inventory) or not privilege(
            connection, "has_schema_privilege", role_oid, namespace_oid, "USAGE"
        ):
            raise RuntimeError("Runtime grant verification failed.")


def verify_current_runtime_role(connection):
    """Check the authenticated login against its effective application schema."""
    if connection.dialect.name != "postgresql":
        raise RuntimeError("Runtime role verification requires PostgreSQL.")
    role, session_role, schema = connection.exec_driver_sql(
        "SELECT current_user, session_user, current_schema()"
    ).one()
    if role != session_role or schema is None:
        raise RuntimeError("Runtime must use its authenticated login and application schema.")
    configure_runtime_role(connection, role, schema)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role")
    parser.add_argument("--schema", required=True)
    parser.add_argument("--apply", action="store_true", help="Add only the required grants")
    args = parser.parse_args()
    with engine.begin() as connection:
        configure_runtime_role(connection, args.role, args.schema, apply=args.apply)
    print("PASS: application runtime grant contract verified.")


if __name__ == "__main__":
    main()
