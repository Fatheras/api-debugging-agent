"""Failure classifications must never carry exception text across the CLI boundary."""
import json

import httpx
import psycopg
import pytest
from google.auth.exceptions import DefaultCredentialsError
from google.genai.errors import ClientError

from api_debugger.live_probe import ProbeFailure
from api_debugger.probe_diagnostics import CheckpointFailure, failure_stage

pytestmark = pytest.mark.offline


@pytest.mark.parametrize("error,code", [
    (DefaultCredentialsError("CANARY credentials"), "credentials_missing"),
    (psycopg.OperationalError("CANARY DSN"), "database_connection_failed"),
    (psycopg.errors.InsufficientPrivilege("CANARY SQL"), "database_permission_denied"),
    (ClientError(403, {"error": {"message": "CANARY response"}}), "provider_http_403"),
    (httpx.ConnectError("CANARY URL"), "transport_error"),
    (TimeoutError("CANARY timeout"), "timeout"),
    (ProbeFailure("final_answer_not_grounded"), "final_answer_not_grounded"),
    (ProbeFailure("CANARY arbitrary code"), "unexpected_error"),
    (RuntimeError("CANARY history"), "invariant_failed"),
    (ValueError("CANARY rejected input"), "unexpected_error"),
])
def test_error_classification_omits_private_data(error, code):
    with pytest.raises(CheckpointFailure) as caught:
        with failure_stage("parent"):
            with failure_stage("first_model_request"):
                raise error
    assert caught.value.public() == {
        "process": "parent", "stage": "first_model_request", "code": code,
    }
    assert "CANARY" not in str(caught.value)
    assert "CANARY" not in json.dumps(caught.value.public())
