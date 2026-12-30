"""Offline lifecycle, isolation, readiness, and safety tests for scripts/demo.sh."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import textwrap
from typing import Any

import pytest
import yaml

pytestmark = pytest.mark.offline

ROOT = Path(__file__).resolve().parents[1]
DEMO_SCRIPT = ROOT / "scripts" / "demo.sh"
COMPOSE_BASE = ROOT / "compose.yaml"
COMPOSE_SMOKE = ROOT / "compose.smoke.yaml"
COMPOSE_DEMO = ROOT / "compose.demo.yaml"
DOCKERIGNORE = ROOT / ".dockerignore"

PROJECT = "api-debugger-managed-demo"
IMAGE = "api-debugger:managed-demo"
IMAGE_ID = "sha256:1111111111111111111111111111111111111111111111111111111111111111"
VOLUME = f"{PROJECT}_checkpoint-postgres"
NETWORK = f"{PROJECT}_default"
LABEL_KEY = "com.api-debugger.demo.managed"
LABEL_PROJ_KEY = "com.api-debugger.demo.project"
SNAPSHOT = "a" * 64
SNAPSHOT_NEW = "b" * 64
REV1 = "c" * 64
REV2 = "d" * 64

PG_SECRET = "CANARY_PG_OWNER_PASSWORD_32CHARS_01"
RT_SECRET = "CANARY_APP_RUNTIME_PASSWORD_32CH_02"
MCP_SECRET = "CANARY_MCP_SERVICE_CREDENTIAL_32_03"
OP_SECRET = "CANARY_APP_OPERATOR_CREDENTIAL_3_04"


def _make_exec(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _write_state(repo: Path, *, snapshot: str | None = SNAPSHOT) -> Path:
    state_dir = repo / ".cache" / "managed-demo"
    state_dir.mkdir(parents=True, exist_ok=True)
    state_file = state_dir / "state.json"
    state_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "project": PROJECT,
                "postgres_owner_password": PG_SECRET,
                "app_runtime_password": RT_SECRET,
                "mcp_service_credential": MCP_SECRET,
                "app_operator_credential": OP_SECRET,
                "corpus_snapshot_id": snapshot,
            }
        ),
        encoding="utf-8",
    )
    state_file.chmod(0o600)
    return state_file


def _default_container(
    repo: Path,
    service: str,
    *,
    running: bool = True,
    health: str = "healthy",
    pid: int = 101,
    started_at: str = "2026-12-29T18:00:00.500000000Z",
    restart_count: int = 0,
    image_id: str = IMAGE_ID,
    labels_override: dict[str, str] | None = None,
    extra_ports: dict[str, object] | None = None,
    worker_env: list[str] | None = None,
    worker_cmd: list[str] | None = None,
    mounts: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    cfg_files = ",".join(
        str(repo / name) for name in ("compose.yaml", "compose.smoke.yaml", "compose.demo.yaml")
    )
    labels = {
        "com.docker.compose.project": PROJECT,
        "com.docker.compose.service": service,
        "com.docker.compose.project.working_dir": str(repo),
        "com.docker.compose.project.config_files": cfg_files,
        "com.docker.compose.oneoff": "False",
        LABEL_KEY: "true",
        LABEL_PROJ_KEY: PROJECT,
    }
    if labels_override is not None:
        labels = labels_override
    ports: dict[str, object] = {}
    host_bindings: dict[str, object] = {}
    if service == "api":
        ports = {"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8000"}]}
        host_bindings = {"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8000"}]}
    if extra_ports is not None:
        ports = extra_ports
        host_bindings = extra_ports
    if mounts is None:
        mounts = (
            [{"Type": "volume", "Name": VOLUME, "Destination": "/var/lib/postgresql/data", "RW": True}]
            if service == "postgres"
            else []
        )
    env = worker_env
    if env is None:
        env = (
            ["AGENT_MODE=stub", "ARTIFACT_BACKEND=local", "LANGGRAPH_STRICT_MSGPACK=true"]
            if service == "worker"
            else []
        )
    cmd = worker_cmd if worker_cmd is not None else (["worker", "--poll-interval", "0.2"] if service == "worker" else [])
    return {
        "Id": f"cid-{service}",
        "Name": f"/{PROJECT}-{service}-1",
        "Image": image_id,
        "RestartCount": restart_count,
        "State": {
            "Status": "running" if running else "exited",
            "Running": running,
            "Paused": False,
            "Restarting": False,
            "OOMKilled": False,
            "ExitCode": 0,
            "Pid": pid if running else 0,
            "StartedAt": started_at,
            "Health": {"Status": health} if service in ("postgres", "mcp") else None,
        },
        "Config": {"Labels": labels, "Env": env, "Cmd": cmd},
        "NetworkSettings": {"Ports": ports},
        "HostConfig": {"PortBindings": host_bindings},
        "Mounts": mounts,
    }


def _default_volume(
    *,
    labels_override: dict[str, str] | None = None,
    name: str = VOLUME,
    created_at: str = "2026-12-29T18:00:00Z",
    mountpoint: str | None = None,
) -> dict[str, object]:
    labels = {
        "com.docker.compose.project": PROJECT,
        "com.docker.compose.volume": "checkpoint-postgres",
        LABEL_KEY: "true",
        LABEL_PROJ_KEY: PROJECT,
    }
    if labels_override is not None:
        labels = labels_override
    return {
        "Name": name,
        "Labels": labels,
        "CreatedAt": created_at,
        "Mountpoint": mountpoint or f"/var/lib/docker/volumes/{name}/_data",
    }


def _default_network(
    *,
    labels_override: dict[str, str] | None = None,
    containers: dict[str, object] | None = None,
    name: str = NETWORK,
) -> dict[str, object]:
    labels = {
        "com.docker.compose.project": PROJECT,
        "com.docker.compose.network": "default",
        LABEL_KEY: "true",
        LABEL_PROJ_KEY: PROJECT,
    }
    if labels_override is not None:
        labels = labels_override
    return {"Id": "net-demo", "Name": name, "Labels": labels, "Containers": containers or {}}


def _default_compose_config() -> dict[str, object]:
    return {
        "name": PROJECT,
        "services": {
            "postgres": {
                "image": "pgvector/pgvector:pg16",
                "ports": [],
                "volumes": [
                    {"type": "volume", "source": "checkpoint-postgres", "target": "/var/lib/postgresql/data"},
                    {"type": "bind", "source": "/repo/deploy/postgres/001-vector.sql", "target": "/docker-entrypoint-initdb.d/001-vector.sql", "read_only": True},
                ],
            },
            "db-migrate": {"image": IMAGE, "environment": {"ARTIFACT_BACKEND": "local"}},
            "bootstrap-role": {"image": IMAGE, "environment": {"ARTIFACT_BACKEND": "local"}},
            "docs-index": {"image": IMAGE, "environment": {"ARTIFACT_BACKEND": "local"}},
            "seed-integration": {"image": IMAGE, "environment": {"ARTIFACT_BACKEND": "local"}},
            "mcp": {"image": IMAGE, "ports": [], "environment": {"ARTIFACT_BACKEND": "local"}},
            "api": {
                "image": IMAGE,
                "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 8000, "published": "8000", "protocol": "tcp"}],
                "environment": {"ARTIFACT_BACKEND": "local"},
            },
            "worker": {
                "image": IMAGE,
                "environment": {
                    "AGENT_MODE": "stub",
                    "ARTIFACT_BACKEND": "local",
                    "LANGGRAPH_STRICT_MSGPACK": "true",
                },
            },
        },
        "volumes": {"checkpoint-postgres": {"name": VOLUME}},
    }


def _default_db_state(*, seq: int = 1, event_type: str = "customer.created", fixture: str = "events") -> dict[str, object]:
    return {
        "has_vector": True,
        "has_app_schema": True,
        "missing_tables": [],
        "missing_columns": [],
        "runtime_role_ready": True,
        "checkpoint_version": 9,
        "corpus_snapshot": SNAPSHOT,
        "document_count": 3,
        "chunk_count": 8,
        "seed": {
            "integration_ref": "lab-demo",
            "fixture": fixture,
            "authorized_scope": "primary",
            "required_api_version": "v1",
            "expected_event": "customer.updated",
            "config_seq": seq,
            "config_revision": REV1 if seq == 1 else REV2,
            "event_type": event_type,
        },
    }


def _default_state(repo: Path, *, with_stack: bool = False) -> dict[str, object]:
    containers = (
        [_default_container(repo, svc) for svc in ("postgres", "mcp", "api", "worker")]
        if with_stack
        else []
    )
    volumes = [_default_volume()] if with_stack else []
    networks = (
        [_default_network(containers={str(c["Id"]): {} for c in containers})]
        if with_stack
        else []
    )
    return {
        "repo": str(repo),
        "compose_version": "5.7.0",
        "compose_config": _default_compose_config(),
        "image_present": with_stack,
        "image_id": IMAGE_ID,
        "containers": containers,
        "volumes": volumes,
        "networks": networks,
        "foreign_published_8000": [],
        "ss_listeners": "",
        "worker_logs": '2026-12-29T18:00:01.100000000Z {"poll_interval":0.2,"status":"ready"}\n',
        "worker_inspect_mutate_after_logs": None,
        "mcp_probe_ok": True,
        "api_ready_code": 200,
        "api_ready_body": {"status": "ready", "checks": {"database": "passed", "mcp": "passed"}},
        "ui_html_code": 200,
        "ui_html_ct": "text/html; charset=utf-8",
        "ui_html_body": '<!doctype html><html><head><script type="module" src="/assets/index-abc123.js"></script></head></html>',
        "ui_js_code": 200,
        "ui_js_ct": "application/javascript; charset=utf-8",
        "ui_js_body": "console.log('demo');",
        "db": _default_db_state() if with_stack else {
            "has_vector": True,
            "has_app_schema": False,
            "missing_tables": ["integrations", "jobs", "operations", "runs", "active_corpus", "corpus_snapshots", "checkpoint_migrations"],
            "missing_columns": ["runs.agent_backend"],
            "runtime_role_ready": False,
            "checkpoint_version": None,
            "corpus_snapshot": None,
            "document_count": 0,
            "chunk_count": 0,
            "seed": None,
        },
        "reset_counts": {
            "queued_jobs": 0,
            "claimed_jobs": 0,
            "recovery_error_jobs": 0,
            "unfinished_operations": 0,
            "applying_runs": 0,
            "clarification_runs": 0,
            "review_runs": 0,
        },
        "reset_schema_override": None,
        "reset_schema_raw_override": None,
        "reset_counts_raw_override": None,
        "psql_fail": False,
        "psql_jobs_fail": False,
        "bootstrap_fail": None,
        "worker_stop_fail": False,
        "worker_ignore_sigterm": False,
        "worker_exit_code_on_kill": 0,
        "worker_oom_on_kill": False,
        "worker_mutate_on_kill": None,
        "mutate_volume_after_reset_safety": False,
        "activate_api_before_volume_rm": False,
        "embedding_status": "ok",
        "uv_import_ok": True,
        "clock_step": 1,
        "clock": 1000,
        "events": [],
    }


def _setup_harness(tmp_path: Path, *, with_stack: bool = False) -> tuple[Path, Path, Path, Path]:
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy2(DEMO_SCRIPT, repo / "scripts" / "demo.sh")
    (repo / "scripts" / "demo.sh").chmod(0o755)
    for compose_file in (COMPOSE_BASE, COMPOSE_SMOKE, COMPOSE_DEMO):
        shutil.copy2(compose_file, repo / compose_file.name)
    (repo / "knowledge").mkdir()
    (repo / "knowledge" / "embedding-manifest.json").write_text("{}\n", encoding="utf-8")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state_path = tmp_path / "fake-state.json"
    state_path.write_text(json.dumps(_default_state(repo, with_stack=with_stack)), encoding="utf-8")
    calls_path = tmp_path / "calls.jsonl"
    calls_path.write_text("", encoding="utf-8")

    fake_docker = textwrap.dedent(
        f"""\
        #!/usr/bin/env python3
        import json, os, re, sys
        from pathlib import Path

        STATE = Path({str(state_path)!r})
        CALLS = Path({str(calls_path)!r})
        args = sys.argv[1:]

        def load():
            return json.loads(STATE.read_text(encoding="utf-8"))

        def save(data):
            STATE.write_text(json.dumps(data), encoding="utf-8")

        def record(kind, extra=None):
            entry = {{"tool": "docker", "kind": kind, "args": args, "cwd": os.getcwd(), "env_keys": sorted(os.environ.keys())}}
            for leak in ("COMPOSE_PROJECT_NAME", "COMPOSE_FILE", "DATABASE_URL", "database_url", "AGENT_MODE", "GOOGLE_CLOUD_PROJECT", "LIVE_SETTINGS", "API_PORT", "PGHOST", "EMBEDDING_MODEL_PATH", "ARTIFACT_BACKEND", "DEMO_EXTRA_LEAK"):
                if leak in os.environ:
                    entry.setdefault("leaked", {{}})[leak] = os.environ[leak]
            if extra:
                entry.update(extra)
            with CALLS.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry) + "\\n")

        if args == ["version"]:
            record("version")
            print("29.9.3")
            sys.exit(0)

        if args[:2] == ["compose", "version"] and "--short" in args:
            record("compose_version")
            print(load()["compose_version"])
            sys.exit(0)

        if args[:1] == ["compose"]:
            # Strip global compose flags
            i = 1
            global_opts = []
            while i < len(args):
                tok = args[i]
                if tok in ("--env-file", "--project-name", "--project-directory", "-f", "--file", "--profile"):
                    global_opts.append((tok, args[i + 1]))
                    i += 2
                else:
                    break
            sub = args[i:]
            st = load()
            if sub[:1] == ["config"]:
                record("compose_config", {{"global_opts": global_opts}})
                print(json.dumps(st["compose_config"]))
                sys.exit(0)
            if sub[:1] == ["build"]:
                record("compose_build", {{"global_opts": global_opts, "sub": sub}})
                st["image_present"] = True
                save(st)
                sys.exit(0)
            if sub[:1] == ["up"]:
                record("compose_up", {{"global_opts": global_opts, "sub": sub}})
                svcs = [t for t in sub[1:] if not t.startswith("-")]
                existing = {{c["Config"]["Labels"].get("com.docker.compose.service"): c for c in st["containers"]}}
                for svc in svcs:
                    if svc not in existing:
                        cfg_files = ",".join(str(Path(st["repo"]) / n) for n in ("compose.yaml", "compose.smoke.yaml", "compose.demo.yaml"))
                        labels = {{
                            "com.docker.compose.project": {PROJECT!r},
                            "com.docker.compose.service": svc,
                            "com.docker.compose.project.working_dir": st["repo"],
                            "com.docker.compose.project.config_files": cfg_files,
                            "com.docker.compose.oneoff": "False",
                            {LABEL_KEY!r}: "true",
                            {LABEL_PROJ_KEY!r}: {PROJECT!r},
                        }}
                        ports = {{"8000/tcp": [{{"HostIp": "127.0.0.1", "HostPort": "8000"}}]}} if svc == "api" else {{}}
                        env = ["AGENT_MODE=stub", "ARTIFACT_BACKEND=local", "LANGGRAPH_STRICT_MSGPACK=true"] if svc == "worker" else []
                        cmd = ["worker", "--poll-interval", "0.2"] if svc == "worker" else []
                        c = {{
                            "Id": f"cid-{{svc}}",
                            "Name": f"/{PROJECT}-{{svc}}-1",
                            "Image": st["image_id"],
                            "RestartCount": 0,
                            "State": {{
                                "Status": "running", "Running": True, "Paused": False, "Restarting": False, "OOMKilled": False, "ExitCode": 0,
                                "Pid": 200, "StartedAt": "2026-12-29T18:00:00.500000000Z",
                                "Health": {{"Status": "healthy"}} if svc in ("postgres", "mcp") else None,
                            }},
                            "Config": {{"Labels": labels, "Env": env, "Cmd": cmd}},
                            "NetworkSettings": {{"Ports": ports}},
                            "HostConfig": {{"PortBindings": ports}},
                            "Mounts": [{{"Type": "volume", "Name": {VOLUME!r}, "Destination": "/var/lib/postgresql/data", "RW": True}}] if svc == "postgres" else [],
                        }}
                        st["containers"].append(c)
                        existing[svc] = c
                    else:
                        existing[svc]["State"]["Running"] = True
                        existing[svc]["State"]["Status"] = "running"
                        existing[svc]["State"]["Pid"] = 201
                if not st["volumes"]:
                    st["volumes"].append({{
                        "Name": {VOLUME!r},
                        "CreatedAt": "2026-12-29T18:00:00Z",
                        "Mountpoint": "/var/lib/docker/volumes/{VOLUME}/_data",
                        "Labels": {{
                            "com.docker.compose.project": {PROJECT!r},
                            "com.docker.compose.volume": "checkpoint-postgres",
                            {LABEL_KEY!r}: "true",
                            {LABEL_PROJ_KEY!r}: {PROJECT!r},
                        }},
                    }})
                if not st["networks"]:
                    st["networks"].append({{
                        "Id": "net-demo",
                        "Name": {NETWORK!r},
                        "Labels": {{
                            "com.docker.compose.project": {PROJECT!r},
                            "com.docker.compose.network": "default",
                            {LABEL_KEY!r}: "true",
                            {LABEL_PROJ_KEY!r}: {PROJECT!r},
                        }},
                        "Containers": {{c["Id"]: {{}} for c in st["containers"]}},
                    }})
                else:
                    st["networks"][0]["Containers"] = {{c["Id"]: {{}} for c in st["containers"]}}
                save(st)
                sys.exit(0)
            if sub[:1] == ["stop"]:
                record("compose_stop", {{"global_opts": global_opts, "sub": sub}})
                svcs = [t for t in sub[1:] if not t.startswith("-") and not t.isdigit()]
                if st.get("worker_stop_fail") and "worker" in svcs:
                    sys.exit(1)
                for c in st["containers"]:
                    if c["Config"]["Labels"].get("com.docker.compose.service") in svcs:
                        c["State"]["Running"] = False
                        c["State"]["Status"] = "exited"
                        c["State"]["Pid"] = 0
                save(st)
                sys.exit(0)
            if sub[:1] == ["down"]:
                record("compose_down", {{"global_opts": global_opts, "sub": sub}})
                if "--volumes" in sub or "-v" in sub:
                    sys.exit(97)
                st["containers"] = []
                st["networks"] = []
                save(st)
                sys.exit(0)
            if sub[:1] == ["run"]:
                svc = sub[-1]
                record("compose_run", {{"global_opts": global_opts, "service": svc, "sub": sub}})
                if st.get("bootstrap_fail") == svc:
                    print(json.dumps({{"status": "failed", "error": "CANARY_ERR_" + {OP_SECRET!r}}}))
                    sys.exit(1)
                db = st["db"]
                if svc == "db-migrate":
                    db["has_app_schema"] = True
                    db["missing_tables"] = []
                    db["missing_columns"] = []
                    db["checkpoint_version"] = 9
                    save(st)
                    print(json.dumps({{"status": "passed", "checkpoint_schema_version": 9}}))
                elif svc == "bootstrap-role":
                    db["runtime_role_ready"] = True
                    save(st)
                    print("runtime_role_ready:app_runtime")
                elif svc == "docs-index":
                    db["corpus_snapshot"] = {SNAPSHOT_NEW!r}
                    db["document_count"] = 3
                    db["chunk_count"] = 8
                    save(st)
                    print(json.dumps({{"status": "passed", "snapshot_id": {SNAPSHOT_NEW!r}, "document_count": 3, "chunk_count": 8}}))
                elif svc == "seed-integration":
                    db["seed"] = {{
                        "integration_ref": "lab-demo",
                        "fixture": "events",
                        "authorized_scope": "primary",
                        "required_api_version": "v1",
                        "expected_event": "customer.updated",
                        "config_seq": 1,
                        "config_revision": {REV1!r},
                        "event_type": "customer.created",
                    }}
                    save(st)
                    print(json.dumps({{"status": "passed", "integration_ref": "lab-demo", "config_seq": 1, "config_revision": {REV1!r}}}))
                sys.exit(0)
            record("compose_other", {{"sub": sub}})
            sys.exit(1)

        if args[:1] == ["kill"]:
            sig = ""
            if "--signal" in args:
                sig = args[args.index("--signal") + 1]
            for a in args:
                if a.startswith("--signal="):
                    sig = a.split("=", 1)[1]
            targets = [t for t in args[1:] if not t.startswith("-") and t != sig and t != "--"]
            record("kill", {{"signal": sig, "targets": targets}})
            st = load()
            for c in st["containers"]:
                if c["Id"] in targets:
                    if st.get("worker_mutate_on_kill"):
                        mut = st["worker_mutate_on_kill"]
                        c["State"].update(mut.get("State", {{}}))
                        if "RestartCount" in mut:
                            c["RestartCount"] = mut["RestartCount"]
                        if "Id" in mut:
                            c["Id"] = mut["Id"]
                    elif not st.get("worker_ignore_sigterm") and not st.get("worker_stop_fail"):
                        c["State"]["Running"] = False
                        c["State"]["Status"] = "exited"
                        c["State"]["Pid"] = 0
                        c["State"]["ExitCode"] = int(st.get("worker_exit_code_on_kill", 0))
                        c["State"]["OOMKilled"] = bool(st.get("worker_oom_on_kill", False))
            save(st)
            sys.exit(0)

        if args[:2] == ["image", "inspect"]:
            st = load()
            if not st["image_present"]:
                sys.exit(1)
            print(st["image_id"])
            sys.exit(0)

        if args[:1] == ["ps"]:
            st = load()
            filters = [args[i + 1] for i, t in enumerate(args) if t == "--filter"]
            ids = []
            for f in filters:
                if f.startswith("publish="):
                    port = f.split("=", 1)[1]
                    for cid in st.get("foreign_published_8000", []):
                        ids.append(cid)
                    for c in st["containers"]:
                        if c["State"]["Running"] and f"{{port}}/tcp" in (c.get("NetworkSettings", {{}}).get("Ports") or {{}}):
                            ids.append(c["Id"])
                elif f.startswith("label=com.docker.compose.project="):
                    proj = f.split("=", 2)[2]
                    ids.extend(c["Id"] for c in st["containers"] if (c["Config"]["Labels"] or {{}}).get("com.docker.compose.project") == proj)
                elif f.startswith("name="):
                    pat = f.split("=", 1)[1]
                    ids.extend(c["Id"] for c in st["containers"] if re.search(pat, c["Name"]))
                elif f.startswith("volume="):
                    vname = f.split("=", 1)[1]
                    ids.extend(c["Id"] for c in st["containers"] if any(m.get("Name") == vname for m in c.get("Mounts", [])))
            for cid in dict.fromkeys(ids):
                print(cid)
            sys.exit(0)

        if args[:1] == ["inspect"]:
            st = load()
            targets = [t for t in args[1:] if t != "--"]
            if len(targets) == 1 and targets[0] == "--format":
                sys.exit(1)
            fmt = None
            if "--format" in args:
                idx = args.index("--format")
                fmt = args[idx + 1]
                targets = [t for t in args[idx + 2:] if t != "--"]
            found = [c for c in st["containers"] if c["Id"] in targets or c["Name"].lstrip("/") in targets]
            if not found:
                sys.exit(1)
            if fmt:
                c = found[0]
                health = (c["State"].get("Health") or {{}}).get("Status", "none")
                print(f"{{str(c['State']['Running']).lower()}}|{{health}}")
                sys.exit(0)
            print(json.dumps(found))
            sys.exit(0)

        if args[:1] == ["logs"]:
            st = load()
            print(st["worker_logs"], end="")
            mut = st.get("worker_inspect_mutate_after_logs")
            if mut:
                for c in st["containers"]:
                    if c["Config"]["Labels"].get("com.docker.compose.service") == "worker":
                        c["State"].update(mut.get("State", {{}}))
                        if "RestartCount" in mut:
                            c["RestartCount"] = mut["RestartCount"]
                st["worker_inspect_mutate_after_logs"] = None
                save(st)
            sys.exit(0)

        if args[:2] == ["volume", "ls"]:
            st = load()
            filters = [args[i + 1] for i, t in enumerate(args) if t == "--filter"]
            names = []
            for f in filters:
                if f.startswith("label=com.docker.compose.project="):
                    proj = f.split("=", 2)[2]
                    names.extend(v["Name"] for v in st["volumes"] if (v.get("Labels") or {{}}).get("com.docker.compose.project") == proj)
                elif f.startswith("name="):
                    pat = f.split("=", 1)[1]
                    names.extend(v["Name"] for v in st["volumes"] if re.search(pat, v["Name"]))
            for n in dict.fromkeys(names):
                print(n)
            sys.exit(0)

        if args[:2] == ["volume", "inspect"]:
            st = load()
            targets = [t for t in args[2:] if t != "--"]
            found = [v for v in st["volumes"] if v["Name"] in targets]
            if not found:
                sys.exit(1)
            print(json.dumps(found))
            sys.exit(0)

        if args[:2] == ["volume", "rm"]:
            record("volume_rm")
            st = load()
            targets = [t for t in args[2:] if t != "--"]
            st["volumes"] = [v for v in st["volumes"] if v["Name"] not in targets]
            st["db"] = {{
                "has_vector": True, "has_app_schema": False,
                "missing_tables": ["integrations", "jobs", "operations", "runs", "active_corpus", "corpus_snapshots", "checkpoint_migrations"],
                "missing_columns": ["runs.agent_backend"],
                "runtime_role_ready": False, "checkpoint_version": None,
                "corpus_snapshot": None, "document_count": 0, "chunk_count": 0, "seed": None,
            }}
            save(st)
            sys.exit(0)

        if args[:2] == ["network", "ls"]:
            st = load()
            filters = [args[i + 1] for i, t in enumerate(args) if t == "--filter"]
            ids = []
            for f in filters:
                if f.startswith("label=com.docker.compose.project="):
                    proj = f.split("=", 2)[2]
                    ids.extend(n["Id"] for n in st["networks"] if (n.get("Labels") or {{}}).get("com.docker.compose.project") == proj)
                elif f.startswith("name="):
                    pat = f.split("=", 1)[1]
                    ids.extend(n["Id"] for n in st["networks"] if re.search(pat, n["Name"]))
            for nid in dict.fromkeys(ids):
                print(nid)
            sys.exit(0)

        if args[:2] == ["network", "inspect"]:
            st = load()
            targets = [t for t in args[2:] if t != "--"]
            found = [n for n in st["networks"] if n["Id"] in targets or n["Name"] in targets]
            if not found:
                sys.exit(1)
            print(json.dumps(found))
            sys.exit(0)

        if args[:1] == ["exec"]:
            st = load()
            if "psql" in args:
                sql = args[-1]
                if "SELECT 1;" in sql:
                    record("psql_runtime_probe")
                    print("1")
                    sys.exit(0)
                if st.get("psql_fail"):
                    record("psql_fail")
                    sys.exit(2)
                if "other_app_tables" in sql:
                    record("psql_reset_tables")
                    raw_ov = st.get("reset_schema_raw_override")
                    if raw_ov is not None:
                        print(raw_ov)
                        sys.exit(0)
                    ov = st.get("reset_schema_override")
                    if ov is not None:
                        print(json.dumps(ov))
                    else:
                        print(json.dumps({{
                            "database": "checkpoint_probe", "has_app_schema": True,
                            "has_jobs": True, "has_operations": True, "has_runs": True,
                            "has_integrations": True, "other_app_tables": 10,
                        }}))
                    sys.exit(0)
                if "unfinished_operations" in sql:
                    if st.get("psql_jobs_fail"):
                        record("psql_reset_jobs_fail")
                        sys.exit(2)
                    api_up = any(c["Config"]["Labels"].get("com.docker.compose.service") == "api" and c["State"]["Running"] for c in st["containers"])
                    worker_up = any(c["Config"]["Labels"].get("com.docker.compose.service") == "worker" and c["State"]["Running"] for c in st["containers"])
                    record("psql_reset_safety", {{"api_running": api_up, "worker_running": worker_up}})
                    raw_counts = st.get("reset_counts_raw_override")
                    if raw_counts is not None:
                        print(raw_counts)
                    else:
                        print(json.dumps(st["reset_counts"]))
                    if st.get("activate_api_before_volume_rm"):
                        for c in st["containers"]:
                            if c["Config"]["Labels"].get("com.docker.compose.service") == "api":
                                c["State"]["Running"] = True
                                c["State"]["Status"] = "running"
                        save(st)
                    if st.get("mutate_volume_after_reset_safety"):
                        st["volumes"][0]["CreatedAt"] = "2026-12-29T19:59:59Z"
                        save(st)
                    sys.exit(0)
                if "FILTER (WHERE status = 'queued')" in sql:
                    record("psql_down_warn")
                    rc = st["reset_counts"]
                    print(f"{{rc['queued_jobs']}}|{{rc['claimed_jobs']}}")
                    sys.exit(0)
                if "EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = 'app' AND table_name = 'jobs')" in sql:
                    print("t" if "jobs" not in st["db"]["missing_tables"] else "f")
                    sys.exit(0)
                if "missing_tables" in sql:
                    db = st["db"]
                    print(json.dumps({{
                        "database": "checkpoint_probe",
                        "has_vector": db["has_vector"],
                        "has_app_schema": db["has_app_schema"],
                        "app_table_count": 20 - len(db["missing_tables"]),
                        "missing_tables": db["missing_tables"],
                        "missing_columns": db["missing_columns"],
                        "runtime_role_ready": db["runtime_role_ready"],
                    }}))
                    sys.exit(0)
                if "checkpoint_migrations" in sql:
                    cv = st["db"]["checkpoint_version"]
                    print("null" if cv is None else str(cv))
                    sys.exit(0)
                if "active_corpus" in sql:
                    db = st["db"]
                    if db["corpus_snapshot"] is None:
                        print("null")
                    else:
                        print(json.dumps({{"snapshot_id": db["corpus_snapshot"], "document_count": db["document_count"], "chunk_count": db["chunk_count"]}}))
                    sys.exit(0)
                if "app.integrations" in sql:
                    print(json.dumps(st["db"]["seed"]))
                    sys.exit(0)
            if "/app/.venv/bin/python" in args:
                record("mcp_probe")
                if st.get("mcp_probe_ok"):
                    print(json.dumps({{"status": "passed", "tool_count": 8}}))
                    sys.exit(0)
                print(json.dumps({{"status": "scope_mismatch", "tool_count": 0}}))
                sys.exit(1)

        record("unknown")
        sys.exit(1)
        """
    )
    _make_exec(bin_dir / "docker", fake_docker)

    fake_uv = textwrap.dedent(
        f"""\
        #!/usr/bin/env python3
        import json, os, sys
        from pathlib import Path

        STATE = Path({str(state_path)!r})
        CALLS = Path({str(calls_path)!r})
        args = sys.argv[1:]
        st = json.loads(STATE.read_text(encoding="utf-8"))
        entry = {{"tool": "uv", "args": args, "cwd": os.getcwd()}}
        for leak in ("COMPOSE_PROJECT_NAME", "DATABASE_URL", "database_url", "AGENT_MODE", "GOOGLE_CLOUD_PROJECT", "LIVE_SETTINGS"):
            if leak in os.environ:
                entry.setdefault("leaked", {{}})[leak] = os.environ[leak]
        with CALLS.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\\n")

        if args[:2] == ["sync", "--frozen"] or (args[:1] == ["sync"] and "--frozen" in args):
            st["uv_import_ok"] = True
            STATE.write_text(json.dumps(st), encoding="utf-8")
            sys.exit(0)
        if "-c" in args:
            code = args[args.index("-c") + 1]
            if "import api_debugger" in code:
                sys.exit(0 if st.get("uv_import_ok", True) else 1)
            if "secrets.token_urlsafe" in code:
                print("\\t".join([{PG_SECRET!r}, {RT_SECRET!r}, {MCP_SECRET!r}, {OP_SECRET!r}]))
                sys.exit(0)
        if "python" in args and "-" in args:
            status = st.get("embedding_status", "ok")
            print(status)
            sys.exit({{"ok": 0, "manifest_invalid": 1, "missing": 2, "corrupt": 3}}[status])
        if "scripts/cache_embedding_model.py" in args:
            st["embedding_status"] = "ok"
            STATE.write_text(json.dumps(st), encoding="utf-8")
            sys.exit(0)
        sys.exit(1)
        """
    )
    _make_exec(bin_dir / "uv", fake_uv)

    fake_curl = textwrap.dedent(
        f"""\
        #!/usr/bin/env python3
        import json, sys
        from pathlib import Path

        st = json.loads(Path({str(state_path)!r}).read_text(encoding="utf-8"))
        args = sys.argv[1:]
        url = args[-1]
        hdr_path = Path(args[args.index("--dump-header") + 1]) if "--dump-header" in args else None
        out_path = Path(args[args.index("--output") + 1]) if "--output" in args else None
        if url.endswith("/health/ready"):
            payload = json.dumps(st["api_ready_body"])
            if out_path:
                out_path.write_text(payload, encoding="utf-8")
                print(st["api_ready_code"], end="")
            else:
                print(f"{{payload}}\\n{{st['api_ready_code']}}", end="")
            sys.exit(0)
        if url.endswith("/"):
            if hdr_path:
                hdr_path.write_text(f"HTTP/1.1 {{st['ui_html_code']}} OK\\r\\nContent-Type: {{st['ui_html_ct']}}\\r\\n\\r\\n", encoding="utf-8")
            if out_path:
                out_path.write_text(st["ui_html_body"], encoding="utf-8")
            print(st["ui_html_code"], end="")
            sys.exit(0)
        if "/assets/" in url:
            if hdr_path:
                hdr_path.write_text(f"HTTP/1.1 {{st['ui_js_code']}} OK\\r\\nContent-Type: {{st['ui_js_ct']}}\\r\\n\\r\\n", encoding="utf-8")
            if out_path:
                out_path.write_text(st["ui_js_body"], encoding="utf-8")
            print(st["ui_js_code"], end="")
            sys.exit(0)
        sys.exit(7)
        """
    )
    _make_exec(bin_dir / "curl", fake_curl)

    fake_ss = textwrap.dedent(
        f"""\
        #!/usr/bin/env python3
        import json, sys
        from pathlib import Path
        st = json.loads(Path({str(state_path)!r}).read_text(encoding="utf-8"))
        text = st.get("ss_listeners", "")
        if text:
            print(text)
        sys.exit(0)
        """
    )
    _make_exec(bin_dir / "ss", fake_ss)

    fake_date = textwrap.dedent(
        f"""\
        #!/usr/bin/env python3
        import json
        from pathlib import Path
        p = Path({str(state_path)!r})
        st = json.loads(p.read_text(encoding="utf-8"))
        val = int(st.get("clock", 1000))
        step = int(st.get("clock_step", 1))
        st["clock"] = val + step
        p.write_text(json.dumps(st), encoding="utf-8")
        print(val)
        """
    )
    _make_exec(bin_dir / "date", fake_date)

    _make_exec(bin_dir / "sleep", "#!/usr/bin/env bash\nexit 0\n")

    real_jq = shutil.which("jq") or "/usr/bin/jq"
    jq_argv_log = tmp_path / "jq-argv.log"
    jq_argv_log.write_text("", encoding="utf-8")
    fake_jq = textwrap.dedent(
        f"""\
        #!/usr/bin/env bash
        printf 'jq|%s\\n' "$*" >> {str(jq_argv_log)!r}
        exec {real_jq!r} "$@"
        """
    )
    _make_exec(bin_dir / "jq", fake_jq)
    return repo, bin_dir, state_path, calls_path


def _run_demo(
    repo: Path,
    bin_dir: Path,
    *args: str,
    cwd: Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(repo.parent),
        "TMPDIR": str(repo.parent),
    }
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(repo / "scripts" / "demo.sh"), *args],
        cwd=str(cwd or repo),
        env=env,
        text=True,
        capture_output=True,
        timeout=20,
    )


def _read_calls(calls_path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in calls_path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _update_state(state_path: Path, fn) -> None:
    data = json.loads(state_path.read_text(encoding="utf-8"))
    fn(data)
    state_path.write_text(json.dumps(data), encoding="utf-8")


def _assert_no_secrets(text: str) -> None:
    for secret in (PG_SECRET, RT_SECRET, MCP_SECRET, OP_SECRET):
        assert secret not in text, f"secret canary leaked in output: {secret[:12]}"


def test_help_and_invalid_commands_do_not_invoke_tools(tmp_path):
    repo, bin_dir, _, calls = _setup_harness(tmp_path)
    for flag in ("--help", "-h"):
        res = _run_demo(repo, bin_dir, flag)
        assert res.returncode == 0
        assert "api-debugger-managed-demo" in res.stdout
        assert "DESTRUCTIVE" in res.stdout
    for bad in ((), ("bogus",), ("--nope",), ("up", "extra")):
        res = _run_demo(repo, bin_dir, *bad)
        assert res.returncode == 2
    assert _read_calls(calls) == []


def test_status_absent_is_read_only_and_creates_no_files(tmp_path):
    repo, bin_dir, _, calls = _setup_harness(tmp_path, with_stack=False)
    res = _run_demo(repo, bin_dir, "status")
    assert res.returncode == 3
    assert "Status: absent" in res.stdout
    assert not (repo / ".cache" / "managed-demo").exists()
    kinds = [c["kind"] for c in _read_calls(calls) if c["tool"] == "docker"]
    assert not any(k in kinds for k in ("compose_build", "compose_up", "compose_run", "compose_down", "volume_rm"))
    assert not any(c["tool"] == "uv" for c in _read_calls(calls))


def test_compose_override_and_dockerignore_isolation():
    demo_yaml = yaml.safe_load(
        COMPOSE_DEMO.read_text(encoding="utf-8").replace("!reset", "").replace("!override", "")
    )
    raw = COMPOSE_DEMO.read_text(encoding="utf-8")
    assert "ports: !reset []" in raw
    assert "ports: !override" in raw
    assert demo_yaml["services"]["worker"]["environment"]["AGENT_MODE"] == "stub"
    assert demo_yaml["services"]["worker"]["environment"]["ARTIFACT_BACKEND"] == "local"
    for svc in ("db-migrate", "bootstrap-role", "docs-index", "seed-integration", "mcp", "api", "worker"):
        assert demo_yaml["services"][svc]["image"] == IMAGE
    ignored = {line.strip() for line in DOCKERIGNORE.read_text(encoding="utf-8").splitlines() if line.strip() and not line.startswith("#")}
    assert "local-planning/" in ignored
    assert ".cache/browser-evidence/" in ignored
    assert ".cache/evaluations/" in ignored
    assert ".cache/portfolio/" in ignored
    assert ".cache/preflight-artifacts/" in ignored
    assert ".cache/managed-demo/" in ignored
    assert ".cache/embedding-model/.cache/" in ignored
    assert ".cache/embedding-model/" not in ignored


def test_up_from_outside_repo_isolates_env_and_compose_selection(tmp_path):
    repo, bin_dir, _, calls = _setup_harness(tmp_path, with_stack=False)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / ".env").write_text("COMPOSE_PROJECT_NAME=foreign\nAPI_PORT=9999\n", encoding="utf-8")
    poison = {
        "COMPOSE_PROJECT_NAME": "evil-project",
        "COMPOSE_FILE": "evil.yaml",
        "DATABASE_URL": "postgresql://bad:bad@evil:5432/prod",
        "database_url": "postgresql://bad:bad@evil:5432/prod",
        "AGENT_MODE": "live",
        "GOOGLE_CLOUD_PROJECT": "real-cloud",
        "LIVE_SETTINGS": "{}",
        "API_PORT": "9999",
        "PGHOST": "evil",
        "EMBEDDING_MODEL_PATH": "/tmp/evil",
        "ARTIFACT_BACKEND": "gcs",
        "DEMO_EXTRA_LEAK": "leak",
    }
    res = _run_demo(repo, bin_dir, "up", cwd=outside, extra_env=poison)
    assert res.returncode == 0, res.stderr
    assert "Managed stub demo is READY." in res.stdout
    assert str(repo / ".cache" / "managed-demo" / "state.json") in res.stdout
    _assert_no_secrets(res.stdout + res.stderr)

    all_calls = _read_calls(calls)
    assert not any("leaked" in c for c in all_calls), all_calls
    compose_calls = [
        c for c in all_calls
        if c.get("kind", "").startswith("compose_") and c.get("kind") != "compose_version"
    ]
    assert compose_calls
    for call in compose_calls:
        opts = call["global_opts"]
        assert ["--env-file", "/dev/null"] in opts
        assert ["--project-name", PROJECT] in opts
        assert ["--project-directory", str(repo)] in opts
        files = [v for k, v in opts if k == "-f"]
        assert files == [str(repo / n) for n in ("compose.yaml", "compose.smoke.yaml", "compose.demo.yaml")]

    # Fresh up ran migrations, runtime role, corpus indexing, and seeding exactly once.
    runs = [c["service"] for c in all_calls if c.get("kind") == "compose_run"]
    assert runs == ["db-migrate", "bootstrap-role", "docs-index", "seed-integration"]
    assert not any(c.get("kind") == "volume_rm" for c in all_calls)


@pytest.mark.parametrize("mutator", [
    lambda cfg: cfg["services"]["postgres"].update({"ports": [{"host_ip": "127.0.0.1", "published": "55432", "target": 5432}]}),
    lambda cfg: cfg["services"]["mcp"].update({"ports": [{"host_ip": "127.0.0.1", "published": "8765", "target": 8765}]}),
    lambda cfg: cfg["services"]["api"].update({"ports": [{"host_ip": "0.0.0.0", "published": "8000", "target": 8000, "protocol": "tcp"}]}),
    lambda cfg: cfg["services"]["worker"]["environment"].update({"AGENT_MODE": "live"}),
    lambda cfg: cfg["services"]["worker"].update({"image": "api-debugger:phase8"}),
])
def test_up_refuses_unsafe_merged_compose_config(tmp_path, mutator):
    repo, bin_dir, state_path, calls = _setup_harness(tmp_path, with_stack=False)
    _update_state(state_path, lambda s: mutator(s["compose_config"]))
    res = _run_demo(repo, bin_dir, "up")
    assert res.returncode == 1
    assert "violation" in res.stderr or "violated" in res.stderr
    assert not any(c.get("kind") in ("compose_build", "compose_up", "compose_run", "volume_rm") for c in _read_calls(calls))


def test_up_refuses_unrelated_port_8000_listener_and_foreign_container(tmp_path):
    repo, bin_dir, state_path, calls = _setup_harness(tmp_path, with_stack=False)
    _update_state(state_path, lambda s: s.update({"ss_listeners": "LISTEN 0 128 127.0.0.1:8000 0.0.0.0:*"}))
    res = _run_demo(repo, bin_dir, "up")
    assert res.returncode == 1
    assert "port 8000" in res.stderr
    assert not any(c.get("kind") in ("compose_up", "compose_down", "compose_stop", "volume_rm") for c in _read_calls(calls))

    _update_state(state_path, lambda s: s.update({"ss_listeners": "", "foreign_published_8000": ["foreign-cid"]}))
    res = _run_demo(repo, bin_dir, "up")
    assert res.returncode == 1
    assert "another container" in res.stderr
    assert not any(c.get("kind") in ("compose_up", "compose_down", "compose_stop", "volume_rm") for c in _read_calls(calls))


@pytest.mark.parametrize("case", ["wrong_project", "missing_managed_label", "wrong_working_dir", "duplicate_service"])
def test_ownership_refusal_blocks_destructive_commands(tmp_path, case):
    repo, bin_dir, state_path, calls = _setup_harness(tmp_path, with_stack=True)
    _write_state(repo)

    def mutate(s):
        api = next(c for c in s["containers"] if c["Config"]["Labels"]["com.docker.compose.service"] == "api")
        if case == "wrong_project":
            api["Config"]["Labels"]["com.docker.compose.project"] = "api-debugger-qa-other"
        elif case == "missing_managed_label":
            api["Config"]["Labels"].pop(LABEL_KEY)
        elif case == "wrong_working_dir":
            api["Config"]["Labels"]["com.docker.compose.project.working_dir"] = "/tmp/other"
        elif case == "duplicate_service":
            dup = json.loads(json.dumps(api))
            dup["Id"] = "cid-api-dup"
            s["containers"].append(dup)

    _update_state(state_path, mutate)
    for cmd in ("reset", "down", "up"):
        res = _run_demo(repo, bin_dir, cmd)
        assert res.returncode == 1, (case, cmd, res.stdout, res.stderr)
    assert not any(c.get("kind") in ("compose_down", "compose_stop", "volume_rm", "compose_up") for c in _read_calls(calls))


@pytest.mark.parametrize("case", ["unlabeled_volume", "extra_volume", "foreign_volume_user", "foreign_network_member"])
def test_volume_and_network_ownership_refusal_blocks_reset(tmp_path, case):
    repo, bin_dir, state_path, calls = _setup_harness(tmp_path, with_stack=True)
    _write_state(repo)

    def mutate(s):
        if case == "unlabeled_volume":
            s["volumes"][0]["Labels"].pop(LABEL_KEY)
        elif case == "extra_volume":
            s["volumes"].append(_default_volume(name="other-vol"))
        elif case == "foreign_volume_user":
            foreign = _default_container(
                repo,
                "postgres",
                labels_override={"com.docker.compose.project": "foreign"},
                mounts=[{"Type": "volume", "Name": VOLUME}],
            )
            foreign["Id"] = "cid-foreign"
            foreign["Name"] = "/foreign-pg"
            s["containers"].append(foreign)
        elif case == "foreign_network_member":
            s["networks"][0]["Containers"]["cid-stranger"] = {}

    _update_state(state_path, mutate)
    res = _run_demo(repo, bin_dir, "reset")
    assert res.returncode == 1
    assert not any(c.get("kind") in ("compose_down", "volume_rm") for c in _read_calls(calls))


@pytest.mark.parametrize("count_key", [
    "queued_jobs",
    "claimed_jobs",
    "recovery_error_jobs",
    "unfinished_operations",
    "applying_runs",
])
def test_reset_refuses_active_or_unfinished_work_and_restores_services(tmp_path, count_key):
    repo, bin_dir, state_path, calls = _setup_harness(tmp_path, with_stack=True)
    _write_state(repo)
    _update_state(state_path, lambda s: s["reset_counts"].update({count_key: 1}))

    res = _run_demo(repo, bin_dir, "reset")
    assert res.returncode == 1
    assert "Reset refused" in res.stderr
    assert f"{count_key}=1" in res.stderr
    _assert_no_secrets(res.stdout + res.stderr)

    all_calls = _read_calls(calls)
    assert not any(c.get("kind") in ("compose_down", "volume_rm") for c in all_calls)
    # Admission gate: api and worker stopped BEFORE reset safety query ran.
    safety = [c for c in all_calls if c.get("kind") == "psql_reset_safety"]
    assert len(safety) == 1
    assert safety[0]["api_running"] is False
    assert safety[0]["worker_running"] is False
    # Previously running services restored after refusal.
    assert any(c.get("kind") == "compose_up" for c in all_calls)


def test_reset_aborts_if_api_reactivates_before_volume_removal(tmp_path):
    repo, bin_dir, state_path, calls = _setup_harness(tmp_path, with_stack=True)
    _write_state(repo)
    _update_state(state_path, lambda s: s.update({"activate_api_before_volume_rm": True}))
    res = _run_demo(repo, bin_dir, "reset")
    assert res.returncode == 1
    assert "became active again" in res.stderr
    assert not any(c.get("kind") in ("compose_down", "volume_rm") for c in _read_calls(calls))


@pytest.mark.parametrize("case", ["psql_jobs_fail", "partial_unknown_schema"])
def test_reset_fails_closed_on_db_inspection_failure(tmp_path, case):
    repo, bin_dir, state_path, calls = _setup_harness(tmp_path, with_stack=True)
    _write_state(repo)
    if case == "psql_jobs_fail":
        _update_state(state_path, lambda s: s.update({"psql_jobs_fail": True}))
    else:
        _update_state(
            state_path,
            lambda s: s.update({
                "reset_schema_override": {
                    "database": "checkpoint_probe", "has_app_schema": True,
                    "has_jobs": False, "has_operations": True, "has_runs": False,
                    "has_integrations": True, "other_app_tables": 2,
                }
            }),
        )
    res = _run_demo(repo, bin_dir, "reset")
    assert res.returncode == 1
    assert not any(c.get("kind") in ("compose_down", "volume_rm") for c in _read_calls(calls))


def test_concurrent_lifecycle_invocation_is_serialized(tmp_path):
    repo, bin_dir, _, calls = _setup_harness(tmp_path, with_stack=True)
    _write_state(repo)
    lock_path = repo / ".cache" / "managed-demo" / "lifecycle.lock"
    with lock_path.open("w", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        res = _run_demo(repo, bin_dir, "reset")
        assert res.returncode == 1
        assert "already running" in res.stderr
    assert not any(c.get("kind") in ("compose_up", "compose_down", "compose_stop", "volume_rm") for c in _read_calls(calls))


def test_bounded_readiness_timeout_when_worker_unavailable(tmp_path):
    repo, bin_dir, state_path, _ = _setup_harness(tmp_path, with_stack=True)
    _write_state(repo)
    # API is ready, UI is valid, worker has NO ready event; advance fake clock quickly.
    _update_state(state_path, lambda s: s.update({"worker_logs": "", "clock_step": 40}))
    status_res = _run_demo(repo, bin_dir, "status")
    assert status_res.returncode == 1
    assert "worker_ready_event_missing" in status_res.stdout

    # Force up to wait (mark image absent so already_ready is False).
    _update_state(state_path, lambda s: s.update({"image_present": False, "clock": 1000, "clock_step": 40}))
    up_res = _run_demo(repo, bin_dir, "up")
    assert up_res.returncode == 1
    assert "timed out" in up_res.stderr
    assert "worker=worker_ready_event_missing" in up_res.stderr


@pytest.mark.parametrize("case", ["stale_same_second", "failed_after_start", "stopped_after_start", "restarted_mid_check"])
def test_stale_or_failed_worker_readiness_rejected(tmp_path, case):
    repo, bin_dir, state_path, _ = _setup_harness(tmp_path, with_stack=True)
    _write_state(repo)

    def mutate(s):
        if case == "stale_same_second":
            # Container StartedAt is .500000000Z; stale log line is .400000000Z in the same second.
            s["worker_logs"] = '2026-12-29T18:00:00.400000000Z {"poll_interval":0.2,"status":"ready"}\n'
        elif case == "failed_after_start":
            s["worker_logs"] = (
                '2026-12-29T18:00:01.000000000Z {"poll_interval":0.2,"status":"ready"}\n'
                '2026-12-29T18:00:01.500000000Z {"status":"failed","error":"WORKER_BUSY"}\n'
            )
        elif case == "stopped_after_start":
            s["worker_logs"] = (
                '2026-12-29T18:00:01.000000000Z {"poll_interval":0.2,"status":"ready"}\n'
                '2026-12-29T18:00:02.000000000Z {"status":"stopped","jobs_completed":0}\n'
            )
        elif case == "restarted_mid_check":
            s["worker_inspect_mutate_after_logs"] = {"RestartCount": 1, "State": {"Pid": 999}}

    _update_state(state_path, mutate)
    res = _run_demo(repo, bin_dir, "status")
    assert res.returncode == 1
    assert "Status: unhealthy" in res.stdout


@pytest.mark.parametrize("case", ["missing_script", "empty_js", "bad_ct"])
def test_missing_or_empty_production_ui_asset_fails_readiness(tmp_path, case):
    repo, bin_dir, state_path, _ = _setup_harness(tmp_path, with_stack=True)
    _write_state(repo)

    def mutate(s):
        if case == "missing_script":
            s["ui_html_body"] = "<!doctype html><html><body>no bundle</body></html>"
        elif case == "empty_js":
            s["ui_js_body"] = ""
        elif case == "bad_ct":
            s["ui_js_ct"] = "text/plain"

    _update_state(state_path, mutate)
    res = _run_demo(repo, bin_dir, "status")
    assert res.returncode == 1
    assert "console_js_asset_" in res.stdout


def test_up_preserves_repaired_integration_and_refuses_incompatible_seed(tmp_path):
    repo, bin_dir, state_path, calls = _setup_harness(tmp_path, with_stack=True)
    _write_state(repo)
    _update_state(state_path, lambda s: s.update({"db": _default_db_state(seq=2, event_type="customer.updated")}))
    res = _run_demo(repo, bin_dir, "up")
    assert res.returncode == 0, res.stderr
    all_calls = _read_calls(calls)
    assert not any(c.get("kind") == "compose_run" for c in all_calls)
    assert not any(c.get("kind") in ("compose_build", "compose_up") for c in all_calls)

    _update_state(state_path, lambda s: s.update({"db": _default_db_state(seq=1, fixture="pagination")}))
    res = _run_demo(repo, bin_dir, "up")
    assert res.returncode == 1
    assert "incompatible" in res.stderr


def test_reset_restores_fresh_seed_and_allows_idle_waiting_runs(tmp_path):
    repo, bin_dir, state_path, calls = _setup_harness(tmp_path, with_stack=True)
    _write_state(repo)
    _update_state(state_path, lambda s: (
        s.update({"db": _default_db_state(seq=2, event_type="customer.updated")}),
        s["reset_counts"].update({"clarification_runs": 1, "review_runs": 1}),
    ))
    res = _run_demo(repo, bin_dir, "reset")
    assert res.returncode == 0, res.stderr
    _assert_no_secrets(res.stdout + res.stderr)
    all_calls = _read_calls(calls)
    kinds = [c.get("kind") for c in all_calls]
    assert "volume_rm" in kinds
    runs = [c["service"] for c in all_calls if c.get("kind") == "compose_run"]
    assert runs == ["db-migrate", "bootstrap-role", "docs-index", "seed-integration"]
    final_state = json.loads(state_path.read_text(encoding="utf-8"))
    assert final_state["db"]["seed"]["config_seq"] == 1
    assert final_state["db"]["seed"]["event_type"] == "customer.created"
    assert len(final_state["volumes"]) == 1


def test_down_preserves_volume_and_handles_repeat_and_busy_worker(tmp_path):
    repo, bin_dir, state_path, calls = _setup_harness(tmp_path, with_stack=True)
    _write_state(repo)
    _update_state(state_path, lambda s: s["reset_counts"].update({"queued_jobs": 1}))

    res = _run_demo(repo, bin_dir, "down")
    assert res.returncode == 0, res.stderr
    assert "queued_jobs=1" in res.stderr
    _assert_no_secrets(res.stdout + res.stderr)
    all_calls = _read_calls(calls)
    assert not any(c.get("kind") == "volume_rm" for c in all_calls)
    assert any(c.get("kind") == "compose_down" for c in all_calls)
    assert len(json.loads(state_path.read_text(encoding="utf-8"))["volumes"]) == 1
    assert (repo / ".cache" / "managed-demo" / "state.json").is_file()

    # Repeated down is safe.
    res2 = _run_demo(repo, bin_dir, "down")
    assert res2.returncode == 0
    assert "preserved" in res2.stdout

    # Busy worker ignoring SIGTERM times out without SIGKILL or compose down.
    repo2, bin_dir2, state_path2, calls2 = _setup_harness(tmp_path / "busy", with_stack=True)
    _write_state(repo2)
    _update_state(state_path2, lambda s: s.update({"worker_ignore_sigterm": True, "clock_step": 40}))
    res3 = _run_demo(repo2, bin_dir2, "down")
    assert res3.returncode == 1
    assert "did not send SIGKILL" in res3.stderr
    busy_calls = _read_calls(calls2)
    kills = [c for c in busy_calls if c.get("kind") == "kill"]
    assert kills and all(c.get("signal") == "SIGTERM" for c in kills)
    assert not any(c.get("kind") == "compose_stop" and "worker" in c.get("sub", []) for c in busy_calls)
    assert not any(c.get("kind") in ("compose_down", "volume_rm") for c in busy_calls)


@pytest.mark.parametrize("cmd", ["down", "reset"])
@pytest.mark.parametrize("scenario", ["timeout_busy", "exit_137", "exit_1", "restarted_during_stop", "prior_exit_137"])
def test_worker_shutdown_never_force_kills_and_aborts_safely(tmp_path, cmd, scenario):
    repo, bin_dir, state_path, calls = _setup_harness(tmp_path, with_stack=True)
    _write_state(repo)

    def mutate(s):
        s["clock_step"] = 40
        if scenario == "timeout_busy":
            s["worker_ignore_sigterm"] = True
        elif scenario == "exit_137":
            s["worker_exit_code_on_kill"] = 137
        elif scenario == "exit_1":
            s["worker_exit_code_on_kill"] = 1
        elif scenario == "restarted_during_stop":
            s["worker_mutate_on_kill"] = {"RestartCount": 1, "State": {"StartedAt": "2026-12-29T18:05:00.000000000Z"}}
        elif scenario == "prior_exit_137":
            w = next(c for c in s["containers"] if c["Config"]["Labels"]["com.docker.compose.service"] == "worker")
            w["State"].update({"Running": False, "Status": "exited", "Pid": 0, "ExitCode": 137})

    _update_state(state_path, mutate)
    res = _run_demo(repo, bin_dir, cmd)
    assert res.returncode == 1, (cmd, scenario, res.stdout, res.stderr)
    _assert_no_secrets(res.stdout + res.stderr)

    all_calls = _read_calls(calls)
    assert not any(c.get("kind") in ("compose_down", "volume_rm") for c in all_calls)
    assert not any(c.get("kind") == "compose_stop" and "worker" in c.get("sub", []) for c in all_calls)
    for kill in [c for c in all_calls if c.get("kind") == "kill"]:
        assert kill["signal"] == "SIGTERM"
        assert kill["targets"] == ["cid-worker"]
    # On reset abort, any restore call must use --no-recreate and never recreate worker.
    if cmd == "reset":
        for up in [c for c in all_calls if c.get("kind") == "compose_up"]:
            assert "--no-recreate" in up["sub"]
            assert "worker" not in up["sub"]


@pytest.mark.parametrize("case", [
    "missing_data_mount",
    "foreign_volume",
    "bind_mount",
    "wrong_destination",
    "volume_changed_during_reset",
    "compose_missing_mount",
])
def test_postgres_volume_binding_and_identity_guards_block_reset(tmp_path, case):
    repo, bin_dir, state_path, calls = _setup_harness(tmp_path, with_stack=True)
    _write_state(repo)

    def mutate(s):
        pg = next(c for c in s["containers"] if c["Config"]["Labels"]["com.docker.compose.service"] == "postgres")
        if case == "missing_data_mount":
            pg["Mounts"] = []
        elif case == "foreign_volume":
            pg["Mounts"] = [{"Type": "volume", "Name": "foreign-pg-vol", "Destination": "/var/lib/postgresql/data", "RW": True}]
        elif case == "bind_mount":
            pg["Mounts"] = [{"Type": "bind", "Source": "/tmp/fake", "Destination": "/var/lib/postgresql/data", "RW": True}]
        elif case == "wrong_destination":
            pg["Mounts"] = [{"Type": "volume", "Name": VOLUME, "Destination": "/var/lib/wrong", "RW": True}]
        elif case == "volume_changed_during_reset":
            s["mutate_volume_after_reset_safety"] = True
        elif case == "compose_missing_mount":
            s["compose_config"]["services"]["postgres"]["volumes"] = []

    _update_state(state_path, mutate)
    res = _run_demo(repo, bin_dir, "reset")
    assert res.returncode == 1, (case, res.stdout, res.stderr)
    _assert_no_secrets(res.stdout + res.stderr)
    assert not any(c.get("kind") in ("compose_down", "volume_rm") for c in _read_calls(calls))


@pytest.mark.parametrize("field,raw_value", [
    ("counts", "{}"),
    ("counts", json.dumps({"claimed_jobs": 0, "recovery_error_jobs": 0, "unfinished_operations": 0, "applying_runs": 0, "clarification_runs": 0, "review_runs": 0})),
    ("counts", json.dumps({"queued_jobs": 0, "recovery_error_jobs": 0, "unfinished_operations": 0, "applying_runs": 0, "clarification_runs": 0, "review_runs": 0})),
    ("counts", json.dumps({"queued_jobs": None, "claimed_jobs": 0, "recovery_error_jobs": 0, "unfinished_operations": 0, "applying_runs": 0, "clarification_runs": 0, "review_runs": 0})),
    ("counts", json.dumps({"queued_jobs": "0", "claimed_jobs": 0, "recovery_error_jobs": 0, "unfinished_operations": 0, "applying_runs": 0, "clarification_runs": 0, "review_runs": 0})),
    ("counts", json.dumps({"queued_jobs": False, "claimed_jobs": 0, "recovery_error_jobs": 0, "unfinished_operations": 0, "applying_runs": 0, "clarification_runs": 0, "review_runs": 0})),
    ("counts", json.dumps({"queued_jobs": [], "claimed_jobs": 0, "recovery_error_jobs": 0, "unfinished_operations": 0, "applying_runs": 0, "clarification_runs": 0, "review_runs": 0})),
    ("counts", json.dumps({"queued_jobs": -1, "claimed_jobs": 0, "recovery_error_jobs": 0, "unfinished_operations": 0, "applying_runs": 0, "clarification_runs": 0, "review_runs": 0})),
    ("counts", json.dumps({"queued_jobs": 1.5, "claimed_jobs": 0, "recovery_error_jobs": 0, "unfinished_operations": 0, "applying_runs": 0, "clarification_runs": 0, "review_runs": 0})),
    ("counts", '{"queued_jobs":0.0,"claimed_jobs":0,"recovery_error_jobs":0,"unfinished_operations":0,"applying_runs":0,"clarification_runs":0,"review_runs":0}'),
    ("counts", '{"queued_jobs":1e0,"claimed_jobs":0,"recovery_error_jobs":0,"unfinished_operations":0,"applying_runs":0,"clarification_runs":0,"review_runs":0}'),
    ("counts", "not-json"),
    ("counts", '{"queued_jobs":0,"claimed_jobs":0,"recovery_error_jobs":0,"unfinished_operations":0,"applying_runs":0,"clarification_runs":0,"review_runs":0}\n{"queued_jobs":1,"claimed_jobs":0,"recovery_error_jobs":0,"unfinished_operations":0,"applying_runs":0,"clarification_runs":0,"review_runs":0}'),
    ("schema", "{}"),
    ("schema", json.dumps({"database": "checkpoint_probe", "has_app_schema": False, "has_jobs": False, "has_operations": False, "has_runs": False, "has_integrations": False, "other_app_tables": 1})),
    ("schema", json.dumps({"database": "checkpoint_probe", "has_app_schema": True, "has_jobs": False, "has_operations": False, "has_runs": False, "has_integrations": True, "other_app_tables": 0})),
    ("schema", json.dumps({"database": "checkpoint_probe", "has_app_schema": True, "has_jobs": False, "has_operations": False, "has_runs": False, "other_app_tables": 0})),
    ("schema", "not-json"),
    ("schema", '{"database":"checkpoint_probe","has_app_schema":false,"has_jobs":false,"has_operations":false,"has_runs":false,"has_integrations":false,"other_app_tables":0}\n{"extra":true}'),
])
def test_reset_rejects_malformed_safety_responses(tmp_path, field, raw_value):
    repo, bin_dir, state_path, calls = _setup_harness(tmp_path, with_stack=True)
    _write_state(repo)
    key = "reset_counts_raw_override" if field == "counts" else "reset_schema_raw_override"
    _update_state(state_path, lambda s: s.update({key: raw_value}))
    res = _run_demo(repo, bin_dir, "reset")
    assert res.returncode == 1, (field, raw_value, res.stdout, res.stderr)
    assert not any(c.get("kind") in ("compose_down", "volume_rm") for c in _read_calls(calls))


def test_uv_commands_anchored_to_repo_root_including_missing_env_sync(tmp_path):
    repo, bin_dir, state_path, calls = _setup_harness(tmp_path, with_stack=False)
    caller = tmp_path / "other-project"
    caller.mkdir()
    decoy = caller / "pyproject.toml"
    decoy.write_text('[project]\nname = "decoy"\n', encoding="utf-8")
    _update_state(state_path, lambda s: s.update({"uv_import_ok": False, "embedding_status": "missing"}))

    res = _run_demo(repo, bin_dir, "up", cwd=caller)
    assert res.returncode == 0, res.stderr
    assert str(repo / ".cache" / "managed-demo" / "state.json") in res.stdout
    assert decoy.read_text(encoding="utf-8") == '[project]\nname = "decoy"\n'
    assert not (caller / ".venv").exists()
    assert not (caller / ".cache").exists()

    uv_calls = [c for c in _read_calls(calls) if c.get("tool") == "uv"]
    assert uv_calls
    for call in uv_calls:
        assert call["cwd"] == str(repo), call
        args = call["args"]
        assert "--project" in args and args[args.index("--project") + 1] == str(repo), call
    assert any(c["args"][:1] == ["sync"] for c in uv_calls)


def test_no_credentials_appear_in_any_subprocess_argv_or_output(tmp_path):
    repo, bin_dir, _, calls = _setup_harness(tmp_path, with_stack=False)
    res = _run_demo(repo, bin_dir, "up")
    assert res.returncode == 0, res.stderr
    _assert_no_secrets(res.stdout + res.stderr)
    for entry in _read_calls(calls):
        argv_text = json.dumps(entry.get("args", []))
        _assert_no_secrets(argv_text)
    jq_argv = (tmp_path / "jq-argv.log").read_text(encoding="utf-8")
    assert jq_argv
    _assert_no_secrets(jq_argv)


@pytest.mark.parametrize("scenario", [
    "healthy_status",
    "failed_status",
    "repeated_healthy_up",
    "readiness_timeout",
    "bootstrap_failure",
])
def test_no_temp_directories_leak_across_status_up_and_failures(tmp_path, scenario):
    tmpdir = tmp_path / "isolated-tmp"
    tmpdir.mkdir()
    with_stack = scenario in ("healthy_status", "failed_status", "repeated_healthy_up", "readiness_timeout")
    repo, bin_dir, state_path, _ = _setup_harness(tmp_path / "case", with_stack=with_stack)
    if with_stack:
        _write_state(repo)
    if scenario == "failed_status":
        _update_state(state_path, lambda s: s.update({"ui_js_body": ""}))
        cmd, expected_rc = "status", 1
    elif scenario == "healthy_status":
        cmd, expected_rc = "status", 0
    elif scenario == "repeated_healthy_up":
        cmd, expected_rc = "up", 0
    elif scenario == "readiness_timeout":
        _update_state(state_path, lambda s: s.update({"image_present": False, "worker_logs": "", "clock_step": 40}))
        cmd, expected_rc = "up", 1
    else:
        _update_state(state_path, lambda s: s.update({"bootstrap_fail": "docs-index"}))
        cmd, expected_rc = "up", 1

    res = _run_demo(repo, bin_dir, cmd, extra_env={"TMPDIR": str(tmpdir)})
    assert res.returncode == expected_rc, (scenario, res.stdout, res.stderr)
    assert list(tmpdir.iterdir()) == [], f"leaked temp entries: {list(tmpdir.iterdir())}"


@pytest.mark.parametrize("version,allowed", [
    ("2.24.0", False),
    ("2.24.3", False),
    ("2.24.4", True),
    ("5.7.0", True),
])
def test_compose_minimum_version_enforced_at_2_24_4(tmp_path, version, allowed):
    repo, bin_dir, state_path, _ = _setup_harness(tmp_path, with_stack=True)
    _write_state(repo)
    _update_state(state_path, lambda s: s.update({"compose_version": version}))
    res = _run_demo(repo, bin_dir, "status")
    if allowed:
        assert res.returncode == 0, res.stderr
    else:
        assert res.returncode == 1
        assert "v2.24.4+" in res.stderr


def test_credential_redaction_on_bootstrap_failure_and_missing_state_refusal(tmp_path):
    repo, bin_dir, state_path, _ = _setup_harness(tmp_path, with_stack=False)
    _update_state(state_path, lambda s: s.update({"bootstrap_fail": "docs-index"}))
    res = _run_demo(repo, bin_dir, "up")
    assert res.returncode == 1
    _assert_no_secrets(res.stdout + res.stderr)

    # Existing volume without state.json refuses cleanly without printing secrets.
    repo2, bin_dir2, _, _ = _setup_harness(tmp_path / "nostate", with_stack=True)
    res2 = _run_demo(repo2, bin_dir2, "up")
    assert res2.returncode == 1
    assert "state.json" in res2.stderr
    _assert_no_secrets(res2.stdout + res2.stderr)


def test_up_records_startup_ownership_outcome_accurately(tmp_path):
    # 1. Absent -> successful startup writes started_from_absent.
    repo_new, bin_new, _, _ = _setup_harness(tmp_path / "new", with_stack=False)
    out_new = tmp_path / "new.outcome"
    out_new.write_text("", encoding="utf-8")
    res_new = _run_demo(repo_new, bin_new, "up", extra_env={"DEMO_STARTUP_OUTCOME_FILE": str(out_new)})
    assert res_new.returncode == 0, res_new.stdout + res_new.stderr
    assert out_new.read_text(encoding="utf-8").strip() == "started_from_absent"

    # 2. Pre-existing ready demo writes reused_existing.
    repo_reuse, bin_reuse, _, _ = _setup_harness(tmp_path / "reuse", with_stack=True)
    _write_state(repo_reuse)
    out_reuse = tmp_path / "reuse.outcome"
    out_reuse.write_text("", encoding="utf-8")
    res_reuse = _run_demo(repo_reuse, bin_reuse, "up", extra_env={"DEMO_STARTUP_OUTCOME_FILE": str(out_reuse)})
    assert res_reuse.returncode == 0, res_reuse.stdout + res_reuse.stderr
    assert out_reuse.read_text(encoding="utf-8").strip() == "reused_existing"

    # 3. Lock conflict leaves outcome file empty.
    repo_lock, bin_lock, _, _ = _setup_harness(tmp_path / "lock", with_stack=False)
    out_lock = tmp_path / "lock.outcome"
    out_lock.write_text("", encoding="utf-8")
    lock_path = repo_lock / ".cache" / "managed-demo" / "lifecycle.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        res_lock = _run_demo(repo_lock, bin_lock, "up", extra_env={"DEMO_STARTUP_OUTCOME_FILE": str(out_lock)})
        assert res_lock.returncode == 1
        assert "already running" in res_lock.stderr
    assert out_lock.read_text(encoding="utf-8") == ""

    # 4. Partial startup failure after beginning from absent records starting_from_absent (never started_from_absent).
    repo_part, bin_part, state_part, _ = _setup_harness(tmp_path / "partial", with_stack=False)
    _update_state(state_part, lambda s: s.update({"bootstrap_fail": "docs-index"}))
    out_part = tmp_path / "partial.outcome"
    out_part.write_text("", encoding="utf-8")
    res_part = _run_demo(repo_part, bin_part, "up", extra_env={"DEMO_STARTUP_OUTCOME_FILE": str(out_part)})
    assert res_part.returncode == 1
    assert out_part.read_text(encoding="utf-8").strip() == "starting_from_absent"

    # 5. Symlink outcome path is ignored without modifying its target.
    target = tmp_path / "target.txt"
    target.write_text("preserve\n", encoding="utf-8")
    sym = tmp_path / "sym.outcome"
    sym.symlink_to(target)
    res_sym = _run_demo(repo_reuse, bin_reuse, "up", extra_env={"DEMO_STARTUP_OUTCOME_FILE": str(sym)})
    assert res_sym.returncode == 0, res_sym.stdout + res_sym.stderr
    assert target.read_text(encoding="utf-8") == "preserve\n"
