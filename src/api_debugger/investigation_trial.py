"""Typed configuration candidates and independent checks over the seeded lab."""

from collections.abc import Callable
from copy import deepcopy
import time
from typing import Annotated, Literal, Protocol
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from api_debugger.config import SnapshotID
from api_debugger.lab.cases import EventType, SavedIntegration, config_fingerprint
from api_debugger.lab.customer_client import EventSyncConfig, EventSyncResult, PaginationConfig
from api_debugger.lab.observations import run_seeded_client
from api_debugger.live_probe import ProbeFailure

Text = Annotated[str, Field(min_length=1, max_length=800)]
EvidenceRef = Annotated[str, Field(min_length=1, max_length=256)]
Identifier = Annotated[str, Field(max_length=64, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]
Selector = Annotated[str, Field(
    max_length=128, pattern=r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*){0,7}$",
)]


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class RecordsPathChange(Action):
    path: Literal["/pagination/records_path"]
    value: Selector


class PaginationKeyChange(Action):
    path: Literal["/pagination/continuation_token_field", "/pagination/cursor_parameter"]
    value: Identifier


class RequestCapChange(Action):
    path: Literal["/pagination/max_requests"]
    value: Annotated[int, Field(ge=1, le=100)]


class EventTypeChange(Action):
    path: Literal["/event_type"]
    value: EventType


Change = Annotated[
    RecordsPathChange | PaginationKeyChange | RequestCapChange | EventTypeChange,
    Field(discriminator="path"),
]


class ProposeConfigPatch(Action):
    """Test a bounded configuration diff against the pinned baseline revision."""

    base_config_revision: SnapshotID
    changes: list[Change] = Field(min_length=1, max_length=5)
    evidence_refs: list[EvidenceRef] = Field(min_length=1, max_length=16)
    explanation: Text
    expected_effect: Text


class AppliedChange(BaseModel):
    model_config = ConfigDict(frozen=True)

    path: str
    before: str | int
    after: str | int


class Proposal(BaseModel):
    model_config = ConfigDict(frozen=True)

    proposal_ref: str
    proposal_revision: int = Field(default=1, ge=1)
    run_ref: str
    integration_ref: str
    corpus_snapshot_id: SnapshotID
    baseline_revision: SnapshotID
    fixture_version: str
    candidate_fingerprint: SnapshotID
    diff: tuple[AppliedChange, ...]
    evidence_refs: tuple[EvidenceRef, ...]
    explanation: Text
    expected_effect: Text


class BaselineEvidence(BaseModel):
    baseline_revision: SnapshotID
    fixture_version: str
    checks: "RunChecks"


class RunChecks(BaseModel):
    """A bounded report from one fresh loopback server and client output."""

    completed: bool
    response_shape: bool
    request_sequence: bool
    complete: bool
    unique: bool
    record_values: bool
    event_delivered: bool | None = None
    event_consumed: bool | None = None
    customer_count: int
    expected_customers: int
    http_responses: int
    received_topics: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return all((self.completed, self.response_shape, self.request_sequence, self.complete,
                    self.unique, self.record_values, self.event_delivered is not False,
                    self.event_consumed is not False))


class TrialResult(BaseModel):
    trial_ref: str = Field(default_factory=lambda: f"trial-{uuid4().hex}")
    proposal_ref: str
    candidate_fingerprint: SnapshotID
    outcome: Literal["passed", "failed", "budget_exhausted", "deadline_exhausted", "lab_failed"]
    http_attempts: int
    baseline_reused: bool
    baseline: RunChecks | None = None
    candidate: RunChecks | None = None
    healthy_regression: RunChecks | None = None
    repeat_baseline: RunChecks | None = None
    reproduced: bool | None = None


class TrialLimits(Protocol):
    trial_http_attempts: int
    deadline: float

    def before_trial_request(self, timeout: float) -> float: ...
    def remaining_timeout(self) -> float: ...


class VerificationLimits:
    """Bounded lab HTTP and active-time limits for post-application verification."""

    def __init__(
        self,
        *,
        max_lab_http_requests: int = 100,
        max_active_seconds: float = 300.0,
        request_timeout_seconds: float = 10.0,
        reserve_request: Callable[[], None] | None = None,
    ) -> None:
        self.reserve_request = reserve_request
        self.lab_request_limit = max_lab_http_requests
        self.request_timeout_seconds = request_timeout_seconds
        self.deadline = time.monotonic() + max_active_seconds
        self.lab_requests = 0
        self.trial_http_attempts = 0

    def remaining_timeout(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise ProbeFailure("deadline_exhausted")
        return min(remaining, self.request_timeout_seconds)

    def before_trial_request(self, timeout: float) -> float:
        bounded = min(timeout, self.remaining_timeout())
        if self.lab_requests >= self.lab_request_limit:
            raise ProbeFailure("lab_budget_exhausted")
        if self.reserve_request is not None:
            self.reserve_request()
        self.lab_requests += 1
        self.trial_http_attempts += 1
        return bounded


CHANGE_ADAPTER: TypeAdapter[Change] = TypeAdapter(Change)


class ProposalRejected(ValueError):
    """A fixed validation code that can be sent back to the model."""


def prepare_proposal(
    action: ProposeConfigPatch, saved: SavedIntegration, *, run_ref: str, snapshot_id: str,
    required_version: str, intended_event: EventType | None,
) -> tuple[Proposal, EventSyncConfig]:
    if action.base_config_revision != saved.revision:
        raise ProposalRejected("STALE_BASELINE")
    if saved.config.pagination.api_version != required_version:
        raise ProposalRejected("REQUIRED_VERSION_MISMATCH")
    values = saved.config.pagination.model_dump()
    event_type = saved.config.event_type
    diff = []
    seen = set()
    for change in action.changes:
        if change.path in seen:
            raise ProposalRejected("DUPLICATE_PATCH_PATH")
        seen.add(change.path)
        field = change.path.rsplit("/", 1)[1]
        if isinstance(change, EventTypeChange):
            if saved.fixture != "events" or change.value != intended_event:
                raise ProposalRejected("EVENT_INTENT_MISMATCH")
            before, event_type = event_type, change.value
        else:
            before, values[field] = values[field], change.value
        if before != change.value:
            diff.append(AppliedChange(path=change.path, before=before, after=change.value))
    if not diff:
        raise ProposalRejected("EMPTY_DIFF")
    if saved.fixture == "events" and event_type != intended_event:
        raise ProposalRejected("EVENT_INTENT_MISMATCH")
    candidate = EventSyncConfig(event_type=event_type, pagination=PaginationConfig.model_validate(values))
    proposal = Proposal(
        proposal_ref=f"proposal-{uuid4().hex}", run_ref=run_ref, integration_ref=saved.integration_ref,
        corpus_snapshot_id=snapshot_id, baseline_revision=saved.revision, fixture_version=saved.fixture_version,
        candidate_fingerprint=config_fingerprint(candidate.model_dump(mode="json")), diff=tuple(sorted(diff, key=lambda row: row.path)),
        evidence_refs=tuple(dict.fromkeys(action.evidence_refs)),
        explanation=action.explanation, expected_effect=action.expected_effect,
    )
    return proposal, candidate


def reconstruct_candidate_from_diff(
    diff: tuple[AppliedChange, ...] | list[AppliedChange],
    saved: SavedIntegration,
    *,
    required_version: str,
    intended_event: EventType | None,
) -> EventSyncConfig:
    """Revalidate a stored typed diff against the current saved config and constraints."""
    if saved.config.pagination.api_version != required_version:
        raise ProposalRejected("REQUIRED_VERSION_MISMATCH")
    if not diff or len(diff) > 5:
        raise ProposalRejected("INVALID_PATCH")
    values = saved.config.pagination.model_dump()
    event_type = saved.config.event_type
    seen: set[str] = set()
    for item in diff:
        if item.path in seen:
            raise ProposalRejected("DUPLICATE_PATCH_PATH")
        seen.add(item.path)
        if item.before == item.after:
            raise ProposalRejected("EMPTY_DIFF")
        try:
            change = CHANGE_ADAPTER.validate_python({"path": item.path, "value": item.after})
        except ValueError:
            raise ProposalRejected("INVALID_PATCH") from None
        field = change.path.rsplit("/", 1)[1]
        if isinstance(change, EventTypeChange):
            if saved.fixture != "events" or change.value != intended_event:
                raise ProposalRejected("EVENT_INTENT_MISMATCH")
            if event_type != item.before:
                raise ProposalRejected("STALE_BASELINE")
            event_type = change.value
        else:
            if values[field] != item.before:
                raise ProposalRejected("STALE_BASELINE")
            values[field] = change.value
    if saved.fixture == "events" and event_type != intended_event:
        raise ProposalRejected("EVENT_INTENT_MISMATCH")
    return EventSyncConfig(event_type=event_type, pagination=PaginationConfig.model_validate(values))


def endpoint_matches(target: str, path: str, cursor: str | None = None) -> bool:
    request = urlsplit(target)
    return request.path == path and parse_qs(request.query, keep_blank_values=True) == (
        {"cursor": [cursor]} if cursor is not None else {}
    )


def verify_run(
    saved: SavedIntegration, config: EventSyncConfig, expected_event: EventType | None,
    required_version: str, limits: TrialLimits, *, healthy_regression: bool = False,
) -> RunChecks:
    scenario = saved.new_scenario()
    api = scenario.api
    if healthy_regression:
        # Keep the regression to one page without orphaning updates to later rows.
        # Use only pre-event records so a genuinely missing target still fails.
        customers_on_page = list(api.pages[None]["customers"])
        if saved.fixture == "events" and expected_event == "customer.updated":
            update_ids = {event["data"]["id"] for event in api.events if event["type"] == expected_event}
            customers_on_page.extend(
                row for cursor, page in api.pages.items() if cursor is not None
                for row in page["customers"] if row["id"] in update_ids
            )
        regression_pages: dict[str | None, dict] = {
            None: {"customers": customers_on_page, "next_cursor": None},
        }
        api.pages = regression_pages
    pages = deepcopy(api.pages)
    expected = {record["id"]: record for page in pages.values() for record in page["customers"]}
    event_sync = saved.fixture == "events"
    events = [event for event in deepcopy(api.events) if event["type"] == expected_event] if event_sync else []
    expected_ids = tuple(event["id"] for event in events)
    for event in events:
        expected[event["data"]["id"]] = event["data"]

    responses = []

    def inspect_page(cursor: str | None, response: object) -> None:
        page = pages[cursor]
        expected_response = page if required_version == "v1" else {
            "data": {"customers": page["customers"]}, "next_cursor": page["next_cursor"],
        }
        responses.append(response == expected_response)

    delivered = consumed = None
    topics = ()
    complete_run = False
    customers = []
    try:
        output = run_seeded_client(
            api, config, event_sync=event_sync,
            before_request=limits.before_trial_request, observe_page=inspect_page,
        )
        complete_run = True
        if isinstance(output, EventSyncResult):
            customers = output.customers
            topics = tuple(event["type"] for event in output.received_events)
            receipts = tuple(receipt["event_id"] for receipt in output.delivery_receipts
                             if receipt["status"] == "delivered")
            delivered = bool(events) and output.received_events == events and receipts == expected_ids
            delivered = delivered and output.delivery_receipts == api.delivery_receipts
            consumed = bool(events) and output.consumed_event_ids == expected_ids
        else:
            customers = output
    except (ValueError, RuntimeError, HTTPError):
        # Selector and pagination errors leave the recorded HTTP observations available.
        pass

    if event_sync:
        delivered = bool(delivered)
        consumed = bool(consumed)
    rows = {record["id"]: record for record in customers}
    targets = [(f"/{required_version}/customers", cursor) for cursor in pages]
    statuses = [200] * len(targets)
    if event_sync:
        targets += [("/v1/subscriptions", None), ("/v1/event-deliveries", None)]
        statuses += [201, 200]
    sequence = (
        len(api.request_targets) == len(targets)
        and all(endpoint_matches(target, path, cursor) for target, (path, cursor) in zip(api.request_targets, targets))
        and [row.status for row in api.request_observations] == statuses
    )
    limits.remaining_timeout()
    return RunChecks(
        completed=complete_run, response_shape=bool(responses) and all(responses), request_sequence=sequence,
        complete=rows.keys() == expected.keys(), unique=len(rows) == len(customers), record_values=rows == expected,
        event_delivered=delivered, event_consumed=consumed, customer_count=len(customers),
        expected_customers=len(expected), http_responses=len(api.request_observations), received_topics=topics,
    )


def run_trial(
    proposal: Proposal, candidate: EventSyncConfig, saved: SavedIntegration,
    intended_event: EventType | None, required_version: str, limits: TrialLimits,
    cached: BaselineEvidence | None,
) -> TrialResult:
    matched = (
        cached is not None and cached.baseline_revision == saved.revision and cached.fixture_version == saved.fixture_version
    )
    result = TrialResult(
        proposal_ref=proposal.proposal_ref, candidate_fingerprint=proposal.candidate_fingerprint,
        outcome="failed", http_attempts=0, baseline_reused=matched,
    )
    start = limits.trial_http_attempts
    try:
        result.baseline = cached.checks if cached is not None and matched else verify_run(
            saved, saved.config, intended_event, required_version, limits,
        )
        result.candidate = verify_run(saved, candidate, intended_event, required_version, limits)
        if not result.baseline.passed and result.candidate.passed:
            result.healthy_regression = verify_run(
                saved, candidate, intended_event, required_version, limits, healthy_regression=True,
            )
            if result.healthy_regression.passed:
                result.repeat_baseline = verify_run(saved, saved.config, intended_event, required_version, limits)
                result.reproduced = result.repeat_baseline == result.baseline
                if result.reproduced:
                    result.outcome = "passed"
    except ProbeFailure as error:
        result.outcome = "deadline_exhausted" if error.args == ("deadline_exhausted",) else "budget_exhausted"
    except OSError:
        result.outcome = "deadline_exhausted" if time.monotonic() >= limits.deadline else "lab_failed"
    result.http_attempts = limits.trial_http_attempts - start
    return result
