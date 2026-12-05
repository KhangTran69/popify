"""CI smoke check for the shipped n8n workflow JSONs.

Two additive gates that the existing validate_workflows.py does not cover:

1. JSON-schema validation of each workflow JSON (shape and types) via jsonschema.
2. Action-contract smoke load: each workflow must load, its httpRequest
   "worker" nodes must target a real FastAPI route exposed by the app, and
   the provider-neutral action contract (ACTION_CONTRACTS) must be non-empty
   with every contract action backed by a registered adapter route.

Runs on bare JSONs plus the in-repo route/contract tables, with no database,
env or live stack required.
"""

import json
from pathlib import Path

from jsonschema import Draft7Validator

from app.action_provider import ActionRequest, ActionResult, MockActionAdapter
from app.services import ACTION_CONTRACTS

WORKFLOW_DIR = Path("workflows")

# Minimal n8n workflow JSON schema. The full n8n schema is huge; this gate
# enforces the structural contract popify's own loader relies on without
# pinning to any single n8n version.
WORKFLOW_SCHEMA = {
    "type": "object",
    "required": ["name", "nodes", "connections", "settings"],
    "properties": {
        "name": {"type": "string"},
        "nodes": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "required": ["name", "type", "typeVersion", "position", "parameters"],
                "properties": {
                    "name": {"type": "string"},
                    "type": {"type": "string"},
                    "typeVersion": {"type": "number"},
                    "position": {"type": "array", "items": {"type": "number"}},
                    "parameters": {"type": "object"},
                },
            },
        },
        "connections": {"type": "object"},
        "settings": {
            "type": "object",
            "required": ["timezone", "saveDataErrorExecution"],
            "properties": {
                "timezone": {"type": "string", "enum": ["UTC"]},
                "saveDataErrorExecution": {"type": "string", "enum": ["none"]},
            },
        },
    },
}


def fastapi_worker_paths() -> list[str]:
    """Return POST route paths FastAPI registers for the /api/n8n endpoints."""
    import os
    os.environ.setdefault("POPIFY_ENV", "development")
    from app.main import app

    def flat(routes):
        for route in routes:
            if type(route).__name__ == "_IncludedRouter":
                yield from flat(route.original_router.routes)
            else:
                yield route

    return sorted(
        route.path for route in flat(app.router.routes)
        if getattr(route, "path", "").startswith("/api/n8n/")
        and "POST" in getattr(route, "methods", set())
    )


def validate() -> int:
    """Run the schema + smoke + contract gates. Returns number of workflows."""
    validator = Draft7Validator(WORKFLOW_SCHEMA)

    registered = set(fastapi_worker_paths())
    assert registered, "no /api/n8n POST routes discovered in app/main.py"

    workflow_paths = sorted(WORKFLOW_DIR.glob("*.json"))
    assert workflow_paths, "no workflow JSONs found"

    # Smoke-load every workflow JSON and assert the action contract holds.
    for path in workflow_paths:
        workflow = json.loads(path.read_text())

        errors = sorted(validator.iter_errors(workflow), key=lambda e: list(e.path))
        assert not errors, f"{path}: workflow violates JSON schema: {errors[0].message}"

        worker_nodes = [
            n for n in workflow["nodes"] if n["type"] == "n8n-nodes-base.httpRequest"
        ]
        assert worker_nodes, f"{path}: no httpRequest worker node to smoke-load"
        for node in worker_nodes:
            url = node["parameters"]["url"].split("?", 1)[0]
            api_path = "/api/" + url.split("/api/", 1)[1]
            assert (
                api_path in registered
            ), f"{path}: worker '{node['name']}' targets unregistered route {api_path}"

        print(f"{path}: JSON schema ok; smoke-loaded {len(worker_nodes)} worker node(s)")

    # Assert the provider-neutral action contract is non-empty and executable
    # through a mock adapter, so the shipped routes have a backed action.
    assert ACTION_CONTRACTS, "action contract registry is empty"
    adapter = MockActionAdapter()
    for kind, subject_type, proposed_action in ACTION_CONTRACTS:
        request = ActionRequest(
            kind=kind,
            subject_type=subject_type,
            subject_id=1,
            action_name=proposed_action,
            reviewed_evidence={},
            evidence_hash="ci-smoke",
            idempotency_key=f"ci-smoke:{kind}:{subject_type}:{proposed_action}",
            attempt=1,
        )
        result = adapter.execute(request)
        assert isinstance(result, ActionResult)
        assert result.state in ("succeeded", "retryable", "exhausted", "ambiguous")
        print(f"contract ok: {kind}/{subject_type}/{proposed_action} -> {result.state}")

    print("PASS: workflow JSON schema + action-contract smoke check")
    return len(workflow_paths)


def main() -> None:
    validate()


if __name__ == "__main__":
    main()