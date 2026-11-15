"""Closed diagnostic vocabulary: never serialize exception messages or causes."""

from contextlib import contextmanager
from functools import wraps

import httpx
import psycopg
from google.auth.exceptions import DefaultCredentialsError, GoogleAuthError
from google.genai.errors import APIError

from api_debugger.accounting import AccountingRefusal, BudgetExceeded, DeadlineExceeded
from api_debugger.live_probe import ProbeFailure


STAGES = frozenset({
    "parent", "budget_validation", "postgres_connect", "postgres_schema",
    "accounting_setup", "run_creation", "local_services", "store_process",
    "resume_process", "child_bootstrap", "model_client", "mcp_discovery",
    "first_model_request", "first_model_validation", "tool_observation",
    "checkpoint_setup", "checkpoint_store", "checkpoint_resume",
    "strict_serializer", "resume_validation", "second_model_request",
    "final_validation", "result_validation",
})
CODES = frozenset({
    "unexpected_error", "invariant_failed", "timeout", "transport_error",
    "credentials_missing", "authentication_failed", "database_connection_failed",
    "database_error", "database_permission_denied", "database_schema_missing",
    "database_table_missing", "budget_exhausted", "deadline_exhausted",
    "accounting_refused", "provider_error", "child_failed", "child_protocol_error",
    "postgres_16_required", "strict_environment_required", "unexpected_tool",
    "missing_model_content", "history_roundtrip_failed", "tool_correlation_failed",
    "invalid_final_content", "final_answer_not_grounded", "checkpoint_store_failed",
    "unexpected_request_counts", "restart_failed", "insufficient_probe_budget",
    "insufficient_probe_time", "input_allowance_exceeded",
    "automatic_execution_must_be_disabled", "reported_usage_exceeded_reservation",
    *(f"provider_http_{code}" for code in (400, 401, 403, 404, 408, 429, 500, 502, 503, 504)),
})


class CheckpointFailure(ProbeFailure):
    def __init__(self, stage, code, process="parent"):
        self.stage = stage if stage in STAGES else "parent"
        self.code = code if code in CODES else "unexpected_error"
        self.process = process if process in {"parent", "store", "resume"} else "parent"
        super().__init__(self.code)

    def public(self):
        return {"process": self.process, "stage": self.stage, "code": self.code}


def error_code(error):
    if isinstance(error, DefaultCredentialsError):
        return "credentials_missing"
    if isinstance(error, GoogleAuthError):
        return "authentication_failed"
    if isinstance(error, APIError):
        code = f"provider_http_{error.code}" if type(error.code) is int else "provider_error"
        return code if code in CODES else "provider_error"
    if isinstance(error, psycopg.Error):
        return {"42501": "database_permission_denied", "3F000": "database_schema_missing",
                "42P01": "database_table_missing"}.get(error.sqlstate,
                "database_connection_failed" if isinstance(error, psycopg.OperationalError) else "database_error")
    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return "timeout"
    if isinstance(error, httpx.TransportError):
        return "transport_error"
    if isinstance(error, BudgetExceeded):
        return "budget_exhausted"
    if isinstance(error, DeadlineExceeded):
        return "deadline_exhausted"
    if isinstance(error, AccountingRefusal):
        return "accounting_refused"
    if (isinstance(error, ProbeFailure) and len(error.args) == 1
            and isinstance(error.args[0], str) and error.args[0] in CODES):
        return error.args[0]
    if isinstance(error, RuntimeError):
        return "invariant_failed"
    return "unexpected_error"


@contextmanager
def failure_stage(name):
    try:
        yield
    except CheckpointFailure:
        raise
    except Exception as error:
        raise CheckpointFailure(name, error_code(error)) from None


def diagnostic_stage(name):
    def decorate(function):
        @wraps(function)
        async def wrapped(*args, **kwargs):
            with failure_stage(name):
                return await function(*args, **kwargs)
        return wrapped
    return decorate
