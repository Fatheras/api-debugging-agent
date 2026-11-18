"""Offline checks by default; inference requires an explicit live-probe flag."""

import platform
from importlib.metadata import version
from typing import Literal

from pydantic import ValidationError
from pydantic_settings import SettingsError

from api_debugger.config import CheckpointRestartSettings, LiveProbeSettings, LocalDependencySettings, load_settings, safe_validation_errors
from api_debugger.local_checks import Check, database_checks, local_artifact_checks


def run_preflight(
    component: Literal["lab", "worker"], mode: Literal["deterministic", "live"],
    live_probe: bool = False, probe: str | None = None,
    check_dependencies: bool = False,
) -> tuple[dict, int]:
    checks: list[Check] = []
    settings: LiveProbeSettings | None = None
    config = None
    dependencies = None
    try:
        if probe is not None and (not live_probe or probe not in ("round-trip", "structured-output", "checkpoint-restart")):
            raise ValueError("probe selector requires live probe")
        config = load_settings(component, mode)
        if check_dependencies:
            dependencies = LocalDependencySettings()
        if live_probe:
            if (component, mode) != ("worker", "live"):
                raise ValueError("unsupported probe mode")
            settings = (CheckpointRestartSettings.from_environment() if probe == "checkpoint-restart"
                        else LiveProbeSettings.from_environment())
    except ValidationError as error:
        checks.append({"check": "configuration", "status": "failed", "errors": safe_validation_errors(error)})
    except SettingsError:
        checks.append({"check": "configuration", "status": "failed", "errors": [{"field": "$", "type": "settings_error"}]})
    except ValueError:
        checks.append({"check": "configuration", "status": "failed", "errors": [{"field": "$", "type": "unsupported_component_mode"}]})
    else:
        checks.append({"check": "configuration", "status": "passed"})
    checks.append({"check": "python", "status": "passed" if platform.python_version_tuple()[:2] == ("3", "13") else "failed", "version": platform.python_version()})
    checks.append({"check": "installed_versions", "status": "passed", "versions": {name: version(name) for name in ("api-debugger", "pydantic", "pydantic-settings")}})
    if config is not None and not any(check["status"] == "failed" for check in checks):
        checks.extend(local_artifact_checks(config, check_dependencies))
        checks.extend(database_checks(dependencies, check_dependencies))
    else:
        for name in ("database", "database_identity", "database_grants", "artifact_presence", "embedding_manifest", "embedding_artifacts"):
            checks.append({"check": name, "status": "not_run", "prerequisite": "Valid configuration"})
    for name, prerequisite in (
        ("model_access", "Explicit bounded --live-probe; dependency checks never run inference"),
        ("mcp", "Phase 2 configured persistent MCP service and discovery contract; current probes create ephemeral services"),
        ("runtime_database_grants", "Phase 5 migrations, app/lab runtime roles and required object grant contract"),
        ("corpus_manifest", "Phase 3 corpus manifest schema and document indexer"),
        ("cloud_identity", "Phase 8 workload identity and cloud connectivity configuration"),
        ("strict_msgpack_behavior", "Explicit checkpoint-restart probe with PostgreSQL"),
    ):
        checks.append({"check": name, "status": "not_run", "prerequisite": prerequisite})
    if live_probe and not any(check["status"] == "failed" for check in checks):
        try:
            from api_debugger.live_probe import manual_probe, manual_structured_probe

            assert settings is not None
            if isinstance(settings, CheckpointRestartSettings):
                from api_debugger.restart_probe import manual_checkpoint_restart
                outcome = manual_checkpoint_restart(settings)
            else:
                runner = manual_structured_probe if probe == "structured-output" else manual_probe
                outcome = runner(settings)
        except Exception as error:
            # Provider/ADC/MCP errors can carry secrets, request URLs or content.
            detail = {"field": "$", "type": "probe_failed"}
            if probe == "checkpoint-restart":
                from api_debugger.probe_diagnostics import CheckpointFailure

                if isinstance(error, CheckpointFailure):
                    detail.update(error.public())
            checks.append({"check": "live_probe", "status": "failed",
                           "errors": [detail]})
        else:
            checks.append({"check": "live_probe", "status": "passed", **outcome})
    return {"component": component, "mode": mode, "checks": checks}, int(any(check["status"] == "failed" for check in checks))
