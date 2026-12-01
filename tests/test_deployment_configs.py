"""Offline structural checks for the Phase 8 Terraform stacks and Helm chart."""

from pathlib import Path
import re

import pytest
import yaml

pytestmark = pytest.mark.offline

ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP_DIR = ROOT / "infra" / "bootstrap"
LAB_DIR = ROOT / "infra" / "lab"
CHART_DIR = ROOT / "deploy" / "chart"


def _read_files(directory: Path, suffixes: tuple[str, ...]) -> dict[Path, str]:
    files: dict[Path, str] = {}
    for path in sorted(directory.rglob("*")):
        if path.is_file() and path.suffix in suffixes:
            files[path] = path.read_text(encoding="utf-8")
    assert files, f"no files found in {directory}"
    return files


def test_deployment_files_have_clean_whitespace_and_trailing_newlines():
    targets = [
        *_read_files(BOOTSTRAP_DIR, (".tf", ".example")).items(),
        *_read_files(LAB_DIR, (".tf", ".example")).items(),
        *_read_files(CHART_DIR, (".yaml", ".yml", ".tpl")).items(),
        (ROOT / "docs" / "gcp-deployment.md", (ROOT / "docs" / "gcp-deployment.md").read_text(encoding="utf-8")),
    ]
    for path, content in targets:
        assert content.endswith("\n"), f"{path} missing trailing newline"
        for lineno, line in enumerate(content.splitlines(), start=1):
            assert not line.endswith((" ", "\t")), f"{path}:{lineno} has trailing whitespace"


def test_terraform_stacks_separate_state_and_exclude_secret_values():
    bootstrap_tf = "\n".join(_read_files(BOOTSTRAP_DIR, (".tf",)).values())
    lab_tf = "\n".join(_read_files(LAB_DIR, (".tf",)).values())

    for stack_name, text in (("bootstrap", bootstrap_tf), ("lab", lab_tf)):
        assert 'variable "project_id"' in text, stack_name
        assert 'variable "region"' in text, stack_name
        resources = set(re.findall(r'^\s*resource\s+"([^"]+)"', text, re.MULTILINE))
        assert "google_secret_manager_secret_version" not in resources, stack_name
        assert "random_password" not in resources, stack_name
        assert "google_sql_user" not in resources, stack_name

    # Explicit project and region have no defaults in either stack.
    for vars_path in (BOOTSTRAP_DIR / "variables.tf", LAB_DIR / "variables.tf"):
        vars_text = vars_path.read_text(encoding="utf-8")
        for var_name in ("project_id", "region"):
            match = re.search(rf'variable "{var_name}"\s*\{{(.*?)\n\}}', vars_text, re.DOTALL)
            assert match is not None, (vars_path, var_name)
            assert "default" not in match.group(1), (vars_path, var_name)

    assert "google_storage_bucket" in bootstrap_tf
    assert "google_artifact_registry_repository" in bootstrap_tf
    assert "prevent_destroy = true" in bootstrap_tf

    assert 'backend "gcs"' in (LAB_DIR / "versions.tf").read_text(encoding="utf-8")
    assert "enable_autopilot    = true" in lab_tf
    assert "enable_private_nodes    = true" in lab_tf
    assert 'database_version    = "POSTGRES_16"' in lab_tf
    assert "ipv4_enabled                                  = false" in lab_tf
    assert "google_service_account_iam_member" in lab_tf
    assert "roles/iam.workloadIdentityUser" in lab_tf
    assert "roles/aiplatform.user" in lab_tf
    assert "roles/cloudsql.client" in lab_tf
    assert '0.0.0.0/0' in (LAB_DIR / "variables.tf").read_text(encoding="utf-8")


def test_helm_chart_values_and_templates_enforce_private_single_worker_boundaries():
    chart = yaml.safe_load((CHART_DIR / "Chart.yaml").read_text(encoding="utf-8"))
    values = yaml.safe_load((CHART_DIR / "values.yaml").read_text(encoding="utf-8"))
    demo = yaml.safe_load((CHART_DIR / "values-demo.yaml").read_text(encoding="utf-8"))
    live = yaml.safe_load((CHART_DIR / "values-live.yaml").read_text(encoding="utf-8"))
    gcs = yaml.safe_load((CHART_DIR / "values-gcs.yaml").read_text(encoding="utf-8"))
    bootstrap = yaml.safe_load((CHART_DIR / "values-bootstrap.yaml").read_text(encoding="utf-8"))

    assert chart["apiVersion"] == "v2"
    assert chart["name"] == "api-debugger"

    assert values["app"]["exposureMode"] == "private"
    assert values["app"]["corpusSnapshotId"] == "0bd8bf4ab4252caff98f05d38792e9fdb61911c087cc10863886109753024b4d"
    assert values["agent"]["mode"] == "stub"
    assert values["artifacts"]["backend"] == "local"
    assert values["worker"]["replicas"] == 1
    assert values["api"]["service"]["type"] == "ClusterIP"
    assert values["mcp"]["service"]["type"] == "ClusterIP"

    assert demo["runtime"]["enabled"] is True
    assert demo["bootstrapJobs"]["enabled"] is False
    assert demo["agent"]["mode"] == "stub"
    assert demo["artifacts"]["backend"] == "local"
    assert demo["worker"]["replicas"] == 1
    assert demo["api"]["service"]["type"] == "ClusterIP"
    assert demo["mcp"]["service"]["type"] == "ClusterIP"

    assert live["runtime"]["enabled"] is True
    assert live["bootstrapJobs"]["enabled"] is False
    assert live["cloud"]["vertexLocation"] == "global"
    assert live["agent"]["mode"] == "live"
    assert live["agent"]["live"]["modelId"] == "gemini-3.8-flash"
    assert live["agent"]["live"]["modelApiVersion"] == "v1"
    assert live["agent"]["live"]["probeInputTokenAllowance"] == 45000
    assert live["agent"]["live"]["maxRunTokens"] == 300000
    assert live["agent"]["live"]["maxEstimatedRunCost"] == "0.30"
    assert live["agent"]["live"]["probePricingRevision"] == "vertex-gemini-3.8-flash-global-2026-11-29"
    assert live["artifacts"]["backend"] == "local"
    assert live["worker"]["replicas"] == 1
    assert live["api"]["service"]["type"] == "ClusterIP"
    assert live["mcp"]["service"]["type"] == "ClusterIP"

    assert bootstrap["runtime"]["enabled"] is False
    assert gcs["artifacts"]["backend"] == "gcs"
    assert re.fullmatch(r"^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$", gcs["artifacts"]["bucket"])
    assert "ARTIFACT_BUCKET" in (CHART_DIR / "templates" / "configmap.yaml").read_text(encoding="utf-8")
    assert bootstrap["bootstrapJobs"]["enabled"] is True
    assert bootstrap["bootstrapJobs"]["migrate"]["enabled"] is True
    assert bootstrap["bootstrapJobs"]["docsIndex"]["enabled"] is True
    assert bootstrap["bootstrapJobs"]["seed"]["enabled"] is True

    helpers = (CHART_DIR / "templates" / "_helpers.tpl").read_text(encoding="utf-8")
    assert "^sha256:[a-f0-9]{64}$" in helpers
    assert 'eq .Values.artifacts.backend "gcs"' in helpers
    assert "--private-ip" in helpers
    assert "--address=127.0.0.1" in helpers
    assert "restartPolicy: Always" in helpers

    for runtime_tpl in ("deployment-api.yaml", "deployment-mcp.yaml", "deployment-worker.yaml"):
        text = (CHART_DIR / "templates" / runtime_tpl).read_text(encoding="utf-8")
        assert "secrets.ownerDb" not in text, runtime_tpl
        assert "OPERATOR_DATABASE_URL" not in text, runtime_tpl
        assert "CORPUS_DATABASE_URL" not in text, runtime_tpl
        assert "cloudSqlProxySidecar" in text, runtime_tpl

    worker_tpl = (CHART_DIR / "templates" / "deployment-worker.yaml").read_text(encoding="utf-8")
    assert "type: Recreate" in worker_tpl
    assert "AGENT_MODE" in worker_tpl
    assert "AGENT_MODEL_ID" in worker_tpl
    assert "GOOGLE_CLOUD_PROJECT" in worker_tpl
    assert "PROBE_PRICING_REVISION" in worker_tpl
    assert "LANGGRAPH_STRICT_MSGPACK" in worker_tpl
    assert "confirmed-stop" in worker_tpl

    for non_worker_tpl in ("deployment-api.yaml", "deployment-mcp.yaml", "configmap.yaml"):
        text = (CHART_DIR / "templates" / non_worker_tpl).read_text(encoding="utf-8")
        assert "AGENT_MODE" not in text, non_worker_tpl
        assert "AGENT_MODEL_ID" not in text, non_worker_tpl
        assert "GOOGLE_CLOUD_PROJECT" not in text, non_worker_tpl
        assert "PROBE_PRICING_REVISION" not in text, non_worker_tpl

    for job_tpl in ("job-migrate.yaml", "job-docs-index.yaml", "job-seed.yaml"):
        text = (CHART_DIR / "templates" / job_tpl).read_text(encoding="utf-8")
        assert "kind: Job" in text, job_tpl
        assert "secrets.ownerDb" in text, job_tpl
        assert "dbOperatorServiceAccountName" in text, job_tpl
        assert "cloudSqlProxySidecar" in text, job_tpl
