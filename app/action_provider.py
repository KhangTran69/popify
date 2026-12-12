"""Provider-neutral outbound action contract and local mock implementation."""

from dataclasses import dataclass
from typing import Literal, Protocol

from app.config import settings
from app.privacy import valid_text_fields

ActionState = Literal["succeeded", "retryable", "exhausted", "ambiguous"]

MOCK_SUCCESS = "Mock action completed; no external API called."
MOCK_FAILURE = "Simulated transient failure; no external request was made."
MOCK_AMBIGUOUS = (
    "Simulated timeout after submission. Confirm provider state before resolving; "
    "automatic retry is blocked."
)
SAFE_MOCK_DETAILS = {
    "succeeded": MOCK_SUCCESS,
    "retryable": MOCK_FAILURE,
    "exhausted": MOCK_FAILURE,
    "ambiguous": MOCK_AMBIGUOUS,
}
SAFE_ADAPTER_DETAILS = {
    "succeeded": "Adapter reported completion; independent provider verification was not performed.",
    "retryable": "Adapter reported non-execution; retry remains subject to the recorded policy.",
    "exhausted": "Adapter reported non-execution; the automatic retry budget is exhausted.",
    "ambiguous": "Adapter outcome is uncertain. Confirm state before resolving; automatic retry is blocked.",
}


@dataclass(frozen=True)
class ActionRequest:
    kind: str
    subject_type: str
    subject_id: int
    action_name: str
    reviewed_evidence: dict
    evidence_hash: str
    idempotency_key: str
    attempt: int

    @property
    def action(self):
        return self.kind, self.subject_type, self.action_name


@dataclass(frozen=True)
class ActionResult:
    state: ActionState
    detail: str
    retry_after_seconds: int | None = None


class ActionAdapter(Protocol):
    def execute(self, request: ActionRequest) -> ActionResult: ...


class MockActionAdapter:
    """Deterministic local outcome simulator controlled by existing settings."""

    def __init__(self, outcome=None):
        self.outcome = outcome

    def execute(self, request: ActionRequest) -> ActionResult:
        if self.outcome == "ambiguous" or (self.outcome is None and settings.mock_action_ambiguous):
            return ActionResult(
                "ambiguous",
                MOCK_AMBIGUOUS,
            )
        if self.outcome in ("retryable", "exhausted"):
            state: ActionState = self.outcome
            return ActionResult(
                state,
                MOCK_FAILURE,
            )
        if self.outcome is None and request.attempt <= settings.mock_action_failures:
            state = "retryable" if request.attempt < settings.max_action_attempts else "exhausted"
            return ActionResult(state, MOCK_FAILURE)
        return ActionResult("succeeded", MOCK_SUCCESS)


def normalize_adapter_result(adapter, request):
    """Convert adapter uncertainty into a safe, non-retryable outcome."""
    try:
        result = adapter.execute(request)
    except Exception:  # noqa: BLE001 - unknown provider outcome must remain ambiguous
        return ActionResult(
            "ambiguous",
            "Adapter execution outcome is uncertain. Confirm state before resolving; automatic retry is blocked.",
        )
    if (
        not isinstance(result, ActionResult)
        or not isinstance(result.state, str)
        or result.state not in {"succeeded", "retryable", "exhausted", "ambiguous"}
        or not isinstance(result.detail, str)
        or not result.detail.strip()
        or not valid_text_fields(result.detail)
        or (
            result.retry_after_seconds is not None
            and (
                result.state != "retryable"
                or type(result.retry_after_seconds) is not int
                or not 0 <= result.retry_after_seconds <= 86400
            )
        )
    ):
        return ActionResult(
            "ambiguous",
            "Adapter returned an invalid result. Confirm state before resolving; automatic retry is blocked.",
        )
    state = result.state
    if state == "retryable" and request.attempt >= settings.max_action_attempts:
        state = "exhausted"
    # An adapter can return otherwise valid text containing customer records,
    # credentials or raw transport data. Keep only built-in, state-specific
    # mock copy or fixed generic text. Never persist arbitrary adapter detail.
    if type(adapter) is MockActionAdapter and result.detail == SAFE_MOCK_DETAILS[state]:
        return ActionResult(state, SAFE_MOCK_DETAILS[state])
    # Exhausting the automatic budget does not waive a provider retry deadline.
    retry_after = result.retry_after_seconds if state in ("retryable", "exhausted") else None
    return ActionResult(state, SAFE_ADAPTER_DETAILS[state], retry_after)
