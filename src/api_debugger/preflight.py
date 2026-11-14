"""Offline checks by default; inference requires an explicit live-probe flag."""

import platform
from importlib.metadata import version

from pydantic import ValidationError
from pydantic_settings import SettingsError

from api_debugger.config import LiveProbeSettings, load_settings, safe_validation_errors


def run_preflight(component: str, mode: str, live_probe: bool = False, probe: str | None = None) -> tuple[dict, int]:
    checks = []
    try:
        if probe is not None and (not live_probe or probe not in ("round-trip", "structured-output")):
            raise ValueError("probe selector requires live probe")
        load_settings(component, mode)
        if live_probe:
            if (component, mode) != ("worker", "live"):
                raise ValueError("unsupported probe mode")
            settings = LiveProbeSettings()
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
    for name in ("database", "model_access", "mcp", "artifact_presence", "embedding_manifest", "strict_msgpack_behavior"):
        checks.append({"check": name, "status": "not_run"})
    if live_probe and not any(check["status"] == "failed" for check in checks):
        try:
            from api_debugger.live_probe import manual_probe, manual_structured_probe

            runner = manual_structured_probe if probe == "structured-output" else manual_probe
            outcome = runner(settings)
        except Exception:
            # Provider/ADC/MCP errors can carry secrets, request URLs or content.
            checks.append({"check": "live_probe", "status": "failed",
                           "errors": [{"field": "$", "type": "probe_failed"}]})
        else:
            checks.append({"check": "live_probe", "status": "passed", **outcome})
    return {"component": component, "mode": mode, "checks": checks}, int(any(check["status"] == "failed" for check in checks))
