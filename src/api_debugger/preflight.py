"""Offline configuration and installed-version checks; never initializes clients."""

import platform
from importlib.metadata import version

from pydantic import ValidationError
from pydantic_settings import SettingsError

from api_debugger.config import load_settings, safe_validation_errors


def run_preflight(component: str, mode: str) -> tuple[dict, int]:
    checks = []
    try:
        load_settings(component, mode)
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
    return {"component": component, "mode": mode, "checks": checks}, int(any(check["status"] == "failed" for check in checks))
