# tests/test_docker.py
# =====================
# Meta-tests for the container/CI configuration files (Dockerfile,
# .dockerignore, .github/workflows/docker.yml, docker-compose.yml).
#
# WHY "META" TESTS?  Docker is not installed on the dev machine, so we
# can't build or run the image here. What we CAN prove locally is that the
# config files agree with the CONTRACTS we designed — the same trick
# test_routes.py uses for server-rendered HTML: read the artifact as text
# and assert on it. The dangerous failure modes are OMISSIONS (the dev
# server's debugger shipped to prod, the SQLite ledger baked into an
# image, a broken main building anyway), so every important rule is
# asserted in BOTH directions: the right thing present, the wrong thing
# absent.
#
# WHAT THESE TESTS CANNOT PROVE: that the image actually builds or serves.
# That's the first green GitHub Actions run (the workflow itself is the
# runtime test), and later the server's first curl.
#
# WHY STRING CHECKS, NOT A YAML PARSER: pyyaml isn't in requirements.txt
# and the prod image shouldn't ship it just for tests. GitHub Actions
# parses the workflow YAML itself — a malformed one fails loudly in CI.
# Indentation-sensitive asserts below are anchored on exact lines, which
# doubles as a basic syntax check.

import json
import os
import re
import subprocess
from pathlib import Path

# Repo root = parent of tests/. Files are read fresh per test-module import;
# these are static config files, not code under test, so module-level reads
# keep each test a one-line assertion with a clear message.
ROOT = Path(__file__).resolve().parent.parent

# GHCR requires lowercase image paths. The repo is ChristopheAwad/portfoliarr,
# so the image is ghcr.io/christopheawad/portfoliarr.
IMAGE = "ghcr.io/christopheawad/portfoliarr"


def _read(filename: str) -> str:
    """Read a config file from the repo root, failing loudly if missing.

    FileNotFoundError would surface as an error rather than a tidy
    assertion failure, so check first and assert with a message that says
    what to create.
    """
    path = ROOT / filename
    assert path.exists(), f"{filename} is missing — create it at the repo root"
    return path.read_text()


def test_shared_version_is_included_in_docker_build_context():
    """Flask cannot start in the image if its root VERSION is excluded."""
    dockerfile = _read("Dockerfile")
    ignored_entries = {
        line.strip().rstrip("/")
        for line in _read(".dockerignore").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }

    assert "COPY . ." in dockerfile
    assert "VERSION" not in ignored_entries


# ---------------------------------------------------------------------------
# Dockerfile
# ---------------------------------------------------------------------------

def test_dockerfile_uses_python_314_slim():
    """Pin the base to python:3.14-slim — the version the dev venv runs.

    A bare `python:latest` would silently bump Python versions on rebuild,
    and non-slim images carry ~200MB of build tooling this app never uses.
    """
    dockerfile = _read("Dockerfile")
    assert "FROM python:3.14-slim" in dockerfile, (
        "Dockerfile must pin FROM python:3.14-slim"
    )


def test_dockerfile_runs_gunicorn_not_dev_server():
    """The container's CMD must be gunicorn, never app.py's dev server.

    `python app.py` starts Flask's dev server with debug=True — its
    interactive debugger lets anyone who can reach the port execute
    arbitrary code. Gunicorn (the production WSGI server) imports the same
    `app` object from app.py via `app:app`; the __main__ guard keeps the
    dev server available for local dev only.
    """
    dockerfile = _read("Dockerfile")
    assert "CMD" in dockerfile, "Dockerfile has no CMD"
    # exec-form JSON array (["gunicorn", ...]) — the shell-free form that
    # lets signals (SIGTERM on `docker stop`) reach gunicorn directly.
    assert 'CMD ["gunicorn"' in dockerfile, (
        "CMD must be exec-form gunicorn, not `python app.py`"
    )
    assert '"app:app"' in dockerfile, "gunicorn must load the app as app:app"
    assert '"0.0.0.0:5000"' in dockerfile, (
        "gunicorn must bind 0.0.0.0:5000 — 127.0.0.1 would only be "
        "reachable inside the container"
    )
    # The absence guard that matters most: no debug flag may ship.
    assert "debug=True" not in dockerfile, (
        "debug=True must never appear in the image — RCE via debugger"
    )
    # CMD must be the LAST instruction: with an ENTRYPOINT in front, the
    # exec-form CMD is what the entrypoint receives as "$@" (and a trailing
    # stray instruction after CMD would be a silent no-op).
    assert dockerfile.rstrip().splitlines()[-1].startswith("CMD"), (
        "CMD must be the last instruction so the entrypoint execs it"
    )


def test_dockerfile_locks_single_process_eight_thread_contract():
    """Caches and SQLite require one Gunicorn process with eight threads."""
    dockerfile = _read("Dockerfile")
    cmd_line = next(
        line for line in dockerfile.splitlines() if line.startswith("CMD ")
    )
    command = json.loads(cmd_line.removeprefix("CMD "))
    assert command == [
        "gunicorn", "--bind", "0.0.0.0:5000",
        "--workers", "1", "--threads", "8", "app:app",
    ]


def test_dockerfile_installs_gosu_and_wires_entrypoint():
    """The image boots as root ONLY so a tiny entrypoint script can repair
    the data volume's ownership — then it must hand off via gosu. Both
    halves of that contract live in the Dockerfile: gosu installed, and
    ENTRYPOINT pointing at the script."""
    dockerfile = _read("Dockerfile")
    assert "gosu" in dockerfile, "gosu must be installed for the drop"
    assert "ENTRYPOINT" in dockerfile and "docker-entrypoint.sh" in dockerfile, (
        "ENTRYPOINT must wire in docker-entrypoint.sh"
    )
    # The old USER-based scheme is gone — a fixed USER would defeat the
    # entrypoint (it needs root to chown the volume).
    assert not [line for line in dockerfile.splitlines()
                if line.startswith("USER")], (
        "no USER directive — privilege dropping happens in the entrypoint"
    )


def test_entrypoint_repairs_volume_then_drops_privileges():
    """The entrypoint contract, piece by piece:
    - `set -e`: fail loudly rather than half-repairing and serving anyway
    - chown /app/instance: named volumes can arrive ROOT-owned (rootless
      docker, containerd image store, NAS quirks) — THE fix for the
      first-deployment crash-loop
    - HOME=/home/appuser: gosu inherits root's env; yfinance caches in $HOME
    - `exec gosu appuser`: REPLACES the root shell with the CMD running as
      appuser — root exists for milliseconds and never serves a request."""
    script = _read("docker-entrypoint.sh")
    assert script.startswith("#!/bin/sh")
    assert "set -e" in script
    assert "chown" in script and "appuser" in script, (
        "entrypoint must repair ownership for appuser"
    )
    assert "/app/instance" in script, (
        "the chown must target the mounted data dir /app/instance"
    )
    assert "HOME=/home/appuser" in script, (
        "HOME must be fixed before the drop or yfinance caches to /root"
    )
    assert "exec gosu appuser" in script, (
        "the entrypoint must end by exec'ing the CMD as appuser"
    )


def test_dockerfile_precreates_instance_dir():
    """/app/instance must exist and be owned by the app user BEFORE USER.

    WHY: docker-compose mounts a named volume over /app/instance. On first
    use Docker seeds the volume's ownership from the image's directory —
    but only if the directory actually exists in the image. Pre-creating
    it (and chowning to the app user) makes that inheritance
    deterministic; skipping it means SQLite can't write its ledger file.
    """
    dockerfile = _read("Dockerfile")
    assert "mkdir -p /app/instance" in dockerfile, (
        "Dockerfile must pre-create /app/instance for the volume to inherit "
        "correct ownership"
    )
    assert "chown" in dockerfile, (
        "instance dir must be chowned to the non-root user"
    )


def test_dockerfile_exposes_5000():
    """EXPOSE 5000 documents the container's listening port."""
    dockerfile = _read("Dockerfile")
    assert "EXPOSE 5000" in dockerfile


# ---------------------------------------------------------------------------
# .dockerignore — the build context must be code only
# ---------------------------------------------------------------------------

def test_dockerignore_excludes_sqlite_data():
    """The transaction ledger must never be baked into an image.

    `instance/` holds the dev SQLite DB with real transactions. Images get
    pushed to a PUBLIC registry — a baked-in DB would leak the ledger. The
    server's DB starts empty (db.init() creates the schema) and lives in a
    Docker volume, never in an image layer.
    """
    dockerignore = _read(".dockerignore")
    assert "instance/" in dockerignore, ".dockerignore must exclude instance/"
    assert "*.db" in dockerignore, ".dockerignore must exclude *.db"


def test_dockerignore_excludes_dev_files():
    """Dev-only baggage must stay out of the build context.

    .venv/ is hundreds of MB of the WRONG platform's packages (Linux image,
    local venv), .git/ bloats the context and leaks history, tests/ and
    __pycache__/ are useless at runtime.
    """
    dockerignore = _read(".dockerignore")
    for entry in (".venv/", "venv/", ".git", "__pycache__/", "tests/"):
        assert entry in dockerignore, f".dockerignore must exclude {entry}"


def test_dockerignore_excludes_android_project():
    """The Python production image must not contain Android build inputs."""
    dockerignore = _read(".dockerignore")
    assert re.search(r"(?m)^android/\s*$", dockerignore), (
        ".dockerignore must exclude the android/ project"
    )


# ---------------------------------------------------------------------------
# requirements.txt
# ---------------------------------------------------------------------------

def test_requirements_includes_gunicorn():
    """gunicorn must be a pinned dependency — the image's CMD needs it.

    Pinned like every other line in this file (==), so the image builds
    reproducibly instead of drifting with each rebuild.
    """
    requirements = _read("requirements.txt")
    lines = [line.strip() for line in requirements.splitlines() if line.strip()]
    gunicorn_lines = [line for line in lines if line.startswith("gunicorn")]
    assert gunicorn_lines, "requirements.txt must include gunicorn"
    assert "==" in gunicorn_lines[0], (
        "gunicorn must be version-pinned (gunicorn==X.Y.Z)"
    )


# ---------------------------------------------------------------------------
# CI workflow (.github/workflows/docker.yml)
# ---------------------------------------------------------------------------

def test_workflow_triggers_on_push_to_main():
    """The image must rebuild every time main moves — that's the feature.

    workflow_dispatch is also allowed (manual runs), but a push filter on
    main is the contract.
    """
    workflow = _read(".github/workflows/docker.yml")
    assert "push:" in workflow, "workflow must have a push trigger"
    assert "branches:" in workflow and "main" in workflow, (
        "push trigger must be filtered to the main branch"
    )


def test_workflow_runs_tests_before_build():
    """The build job must be gated on a green test job.

    The whole point of publishing on main is that main is trustworthy — so
    the full pytest suite runs first, and the build job declares
    `needs: test` so GitHub Actions skips it entirely when tests fail.
    A red main must NEVER produce an image that lands on the server.
    """
    workflow = _read(".github/workflows/docker.yml")
    assert "python -m pytest" in workflow, (
        "test job must run the full suite"
    )
    needs_lines = [line for line in workflow.splitlines() if "needs:" in line]
    assert any("test" in line for line in needs_lines), (
        "build job must declare needs: test"
    )


def test_workflow_pushes_to_ghcr():
    """The image lands on ghcr.io/christopheawad/portfoliarr.

    Two contracts in one: the right registry path (lowercase — GHCR
    rejects mixed case), and `packages: write` so the built-in GITHUB_TOKEN
    is allowed to push (that's why no registry secrets are needed at all).
    """
    workflow = _read(".github/workflows/docker.yml")
    assert IMAGE in workflow, f"workflow must push to {IMAGE}"
    assert "packages: write" in workflow, (
        "workflow needs packages: write permission to push to GHCR"
    )


def test_workflow_tags_latest_and_sha():
    """Every push tags :latest (what the server pulls) and :<sha>.

    latest = convenient moving pointer; the SHA tag = an immutable record
    of exactly what a given server was running at any point in time.
    """
    workflow = _read(".github/workflows/docker.yml")
    assert f"{IMAGE}:latest" in workflow, "missing :latest tag"
    assert "github.sha" in workflow, "missing the git-SHA tag"


def test_workflow_smoke_tests_exact_image_before_push():
    """CI must run the built image successfully before publishing it."""
    workflow = _read(".github/workflows/docker.yml")
    smoke_at = workflow.index("Smoke test image")
    push_at = workflow.index("Push tested image")
    assert smoke_at < push_at
    for contract in (
        "docker run", "/preferences", "/proc/1/status", "/app/instance",
        "docker restart", "docker stop",
    ):
        assert contract in workflow, f"smoke test must include {contract}"
    assert "load: true" in workflow, (
        "the image under test must be loaded into Docker"
    )
    assert workflow.count('docker port "$container" 5000/tcp') == 2, (
        "the random host port must be rediscovered after container restart"
    )


# ---------------------------------------------------------------------------
# CI workflow optimizations (PR test runs, concurrency, pip cache, scoped
# permissions, and skipping Docker rebuilds for docs/tests-only pushes)
# ---------------------------------------------------------------------------

ZERO_SHA = "0000000000000000000000000000000000000000"


def _job_section(workflow: str, start_marker: str, end_marker: str | None = None) -> str:
    """Return the text of one job (from its marker to the next job/EOF)."""
    start = workflow.index(start_marker)
    if end_marker is None:
        return workflow[start:]
    return workflow[start:workflow.index(end_marker, start)]


def _detect_step_block(workflow: str) -> str:
    """Return the raw `detect-docker-changes` step text (id: changes)."""
    lines = workflow.splitlines()
    id_at = next(i for i, line in enumerate(lines) if line.strip() == "id: changes")
    # Step start: walk back to the `- name:` line of this step.
    start = id_at
    while not lines[start].lstrip().startswith("- name:"):
        start -= 1
    # Step end: next step at the same indent, or EOF.
    step_indent = len(lines[start]) - len(lines[start].lstrip())
    end = id_at + 1
    while end < len(lines):
        line = lines[end]
        if line.strip() and (len(line) - len(line.lstrip())) == step_indent \
                and line.lstrip().startswith("- name:"):
            break
        end += 1
    return "\n".join(lines[start:end])


def _detect_script(workflow: str | None = None) -> str:
    """Extract and dedent the `run: |` block of the detect step."""
    workflow = workflow if workflow is not None else _read(".github/workflows/docker.yml")
    block_lines = _detect_step_block(workflow).splitlines()
    run_at = next(
        i for i, line in enumerate(block_lines)
        if re.match(r"\s*run:\s*\|?\s*$", line)
    )
    run_indent = len(block_lines[run_at]) - len(block_lines[run_at].lstrip())
    body: list[str] = []
    for line in block_lines[run_at + 1:]:
        if line.strip() == "":
            body.append("")
            continue
        indent = len(line) - len(line.lstrip())
        if indent <= run_indent:
            break
        body.append(line[run_indent + 2:])
    return "\n".join(body).strip("\n") + "\n"


def test_workflow_header_states_runtime_affecting_latest_contract():
    workflow = _read(".github/workflows/docker.yml")
    assert "latest runtime-affecting state of main" in workflow, (
        "header must state :latest reflects the latest runtime-affecting "
        "state of main"
    )
    assert "strict subset of .dockerignore" in workflow, (
        "header must clarify the allowlist is a strict subset of .dockerignore"
    )


def test_workflow_triggers_on_pull_request_to_main():
    workflow = _read(".github/workflows/docker.yml")
    on_block = workflow[workflow.index("\non:") + 1:workflow.index("\npermissions:")]
    assert re.search(r"(?m)^  pull_request:\s*$", on_block), (
        "workflow must have a pull_request trigger so PRs run pytest"
    )
    assert re.search(r"(?m)^  push:\s*\n    branches: \[main\]\s*$", on_block), (
        "push trigger must stay filtered to main"
    )
    assert "workflow_dispatch:" in on_block, "manual trigger must stay"


def test_workflow_concurrency_cancels_prs_and_queues_main():
    workflow = _read(".github/workflows/docker.yml")
    assert "concurrency:" in workflow, "workflow must declare concurrency"
    assert "group: docker-${{ github.ref }}" in workflow, (
        "concurrency group must be per-ref docker-${{ github.ref }}"
    )
    assert "cancel-in-progress: ${{ github.event_name == 'pull_request' }}" in workflow, (
        "PR runs must cancel in progress; main runs must queue, not cancel"
    )


def test_workflow_packages_write_scoped_to_build_job_only():
    workflow = _read(".github/workflows/docker.yml")
    header = workflow[:workflow.index("\njobs:")]
    assert not any(
        line.strip().startswith("packages:")
        for line in header.splitlines()
    ), "workflow-level permissions must not grant packages: write"
    assert re.search(r"(?m)^permissions:\s*\n  contents: read\s*$", header), (
        "workflow-level permissions must be contents: read only"
    )
    test_job = _job_section(workflow, "  test:\n", "  build-and-push:\n")
    assert "packages: write" not in test_job, (
        "test job must stay read-only (no packages: write)"
    )
    assert "actions: read" in test_job, (
        "test job needs actions: read to query prior docker.yml runs"
    )
    assert "contents: read" in test_job, (
        "test job must keep contents: read"
    )
    build_job = _job_section(workflow, "  build-and-push:\n")
    assert "packages: write" in build_job, (
        "build-and-push job must carry packages: write"
    )
    assert "contents: read" in build_job, (
        "build-and-push job must also carry contents: read"
    )


def test_workflow_timeouts_and_pip_cache_and_checkout_v5():
    workflow = _read(".github/workflows/docker.yml")
    test_job = _job_section(workflow, "  test:\n", "  build-and-push:\n")
    build_job = _job_section(workflow, "  build-and-push:\n")
    assert "timeout-minutes: 15" in test_job, "test job needs timeout-minutes: 15"
    assert "timeout-minutes: 20" in build_job, (
        "build-and-push job needs timeout-minutes: 20"
    )
    assert 'cache: "pip"' in test_job, 'setup-python must use cache: "pip"'
    assert "cache-dependency-path: requirements.txt" in test_job, (
        "pip cache must key on requirements.txt"
    )
    assert workflow.count("actions/checkout@v5") == 2, (
        "both jobs must standardize on actions/checkout@v5"
    )
    assert "actions/checkout@v4" not in workflow, (
        "no job may stay on actions/checkout@v4"
    )
    assert "actions/checkout@v5" in test_job
    assert "actions/checkout@v5" in build_job


def test_workflow_build_job_gated_off_for_pull_requests():
    workflow = _read(".github/workflows/docker.yml")
    build_job = _job_section(workflow, "  build-and-push:\n")
    assert (
        "if: github.event_name != 'pull_request' && "
        "(github.event_name == 'workflow_dispatch' || "
        "needs.test.outputs.build_docker == 'true')" in build_job
    ), "build-and-push must be skipped for PRs and docs-only pushes"
    assert "needs: test" in build_job
    assert "build_docker: ${{ steps.changes.outputs.build_docker }}" in workflow, (
        "test job must expose build_docker output from the changes step"
    )
    assert "id: changes" in workflow, "detect step must have id: changes"


def test_detect_step_env_and_no_interpolation_in_run_block():
    workflow = _read(".github/workflows/docker.yml")
    block = _detect_step_block(workflow)
    for var, expr in (
        ("EVENT_NAME", "${{ github.event_name }}"),
        ("AFTER", "${{ github.sha }}"),
        ("REPO", "${{ github.repository }}"),
        ("GH_TOKEN", "${{ secrets.GITHUB_TOKEN }}"),
    ):
        assert f"{var}: {expr}" in block, (
            f"detect step must pass {var} via env (never inside run:)"
        )
    script = _detect_script(workflow)
    assert "${{" not in script, (
        "detect run: block must not interpolate ${{ }} (injection risk); "
        "values must arrive via env"
    )


def test_detect_script_defaults_true_before_compare_and_checks_300_first():
    workflow = _read(".github/workflows/docker.yml")
    script = _detect_script(workflow)
    default_at = script.index('echo "build_docker=true" >> "$GITHUB_OUTPUT"')
    compare_at = script.index("gh api")
    assert default_at < compare_at, (
        "build_docker=true must be the default written before any compare call"
    )
    limit_at = script.index("-ge 300")
    allowlist_at = script.index("^android/")
    assert limit_at < allowlist_at, (
        "the >= 300 truncation check must run before the allowlist loop"
    )
    for pattern in (
        r"^android/",
        r"^tests/",
        r"^\.github/workflows/(build|release)-android\.yml$",
        r"^(AGENTS|project-brief|roadmap|feature)\.md$",
    ):
        assert pattern in script, f"allowlist must pin {pattern}"


def _run_detect(
    tmp_path,
    *,
    event_name,
    last_success_sha="lastgood123",
    files=None,
    runs_exit=0,
    compare_exit=0,
    raw_runs_response=None,
    raw_compare_response=None,
):
    """Run the extracted detect script against a stub `gh` binary that records
    and validates the exact GitHub API URLs requested."""
    workflow = _read(".github/workflows/docker.yml")
    script = _detect_script(workflow)

    runs_path = tmp_path / "runs.json"
    if raw_runs_response is not None:
        runs_path.write_text(raw_runs_response)
    elif last_success_sha:
        runs_path.write_text(json.dumps({
            "workflow_runs": [
                {"head_sha": last_success_sha, "conclusion": "success"},
            ]
        }))
    else:
        runs_path.write_text(json.dumps({"workflow_runs": []}))

    compare_path = tmp_path / "compare.json"
    if raw_compare_response is not None:
        compare_path.write_text(raw_compare_response)
    else:
        compare_path.write_text(json.dumps(
            {"files": [{"filename": f} for f in (files or [])]}
        ))

    calls_path = tmp_path / "gh_calls.log"
    calls_path.write_text("")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    gh_stub = bin_dir / "gh"
    gh_stub.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "$GH_STUB_CALLS"\n'
        'case "$2" in\n'
        '  *"/actions/workflows/docker.yml/runs"*) \n'
        '    if [ "${GH_RUNS_EXIT:-0}" != "0" ]; then exit "$GH_RUNS_EXIT"; fi\n'
        '    cat "$GH_RUNS_RESPONSE"\n'
        '    ;;\n'
        '  *"/compare/"*) \n'
        '    if [ "${GH_COMPARE_EXIT:-0}" != "0" ]; then exit "$GH_COMPARE_EXIT"; fi\n'
        '    cat "$GH_COMPARE_RESPONSE"\n'
        '    ;;\n'
        '  *)\n'
        '    echo "unexpected gh api path: $2" >&2\n'
        '    exit 99\n'
        '    ;;\n'
        'esac\n'
    )
    gh_stub.chmod(0o755)

    script_path = tmp_path / "detect.sh"
    script_path.write_text(script)
    output_path = tmp_path / "github_output"
    output_path.write_text("")

    env = {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "EVENT_NAME": event_name,
        "AFTER": "after1234567890abcdef",
        "REPO": "owner/repo",
        "GH_TOKEN": "test-token",
        "GITHUB_OUTPUT": str(output_path),
        "GH_RUNS_RESPONSE": str(runs_path),
        "GH_COMPARE_RESPONSE": str(compare_path),
        "GH_RUNS_EXIT": str(runs_exit),
        "GH_COMPARE_EXIT": str(compare_exit),
        "GH_STUB_CALLS": str(calls_path),
    }
    result = subprocess.run(
        ["bash", str(script_path)], env=env, capture_output=True, text=True,
    )
    assert result.returncode == 0, (
        f"detect script must exit 0 (fail-safe to build), got "
        f"{result.returncode}: {result.stdout} {result.stderr}"
    )
    values = [
        line.removeprefix("build_docker=")
        for line in output_path.read_text().splitlines()
        if line.startswith("build_docker=")
    ]
    assert values, (
        f"detect script wrote no build_docker output; "
        f"stdout={result.stdout!r} stderr={result.stderr!r}"
    )
    calls = [line for line in calls_path.read_text().splitlines() if line]
    return values[-1], calls  # last write wins, as in GitHub Actions output files


def test_detect_pull_request_never_builds(tmp_path):
    val, calls = _run_detect(tmp_path, event_name="pull_request")
    assert val == "false"
    assert calls == []


def test_detect_workflow_dispatch_always_builds(tmp_path):
    val, calls = _run_detect(tmp_path, event_name="workflow_dispatch")
    assert val == "true"
    assert calls == []


def test_detect_push_with_no_or_zero_prior_success_builds(tmp_path):
    val, _ = _run_detect(tmp_path, event_name="push", last_success_sha="")
    assert val == "true"
    val, _ = _run_detect(tmp_path, event_name="push", last_success_sha=ZERO_SHA)
    assert val == "true"


def test_detect_push_when_runs_or_compare_api_fails_builds(tmp_path):
    val, _ = _run_detect(
        tmp_path, event_name="push",
        files=["android/app/src/Main.kt"], runs_exit=1,
    )
    assert val == "true"
    val, _ = _run_detect(
        tmp_path, event_name="push",
        files=["android/app/src/Main.kt"], compare_exit=1,
    )
    assert val == "true"


def test_detect_push_with_zero_changed_files_builds(tmp_path):
    val, _ = _run_detect(tmp_path, event_name="push", files=[])
    assert val == "true"


def test_detect_push_with_300_changed_files_builds(tmp_path):
    files = [f"android/file{i}.kt" for i in range(300)]
    val, _ = _run_detect(tmp_path, event_name="push", files=files)
    assert val == "true"


def test_detect_push_with_only_dockerignored_files_skips_build(tmp_path):
    files = [
        "android/app/src/Main.kt",
        "tests/test_app.py",
        ".github/workflows/release-android.yml",
        "AGENTS.md",
    ]
    val, calls = _run_detect(
        tmp_path, event_name="push", last_success_sha="goodsha111", files=files,
    )
    assert val == "false"
    assert calls == [
        "api repos/owner/repo/actions/workflows/docker.yml/runs?branch=main&event=push&status=success&per_page=1",
        "api repos/owner/repo/compare/goodsha111...after1234567890abcdef",
    ]


def test_detect_push_after_failed_runtime_push_rebuilds(tmp_path):
    """If push A (app.py) failed/cancelled and push B only touched roadmap.md,
    comparing from the last successful push S includes both app.py and
    roadmap.md, so build_docker stays true."""
    val, calls = _run_detect(
        tmp_path,
        event_name="push",
        last_success_sha="lastsuccessS",
        files=["app.py", "roadmap.md"],
    )
    assert val == "true"
    assert calls[1] == "api repos/owner/repo/compare/lastsuccessS...after1234567890abcdef"


def test_detect_push_with_invalid_json_responses_builds(tmp_path):
    val, _ = _run_detect(
        tmp_path, event_name="push", raw_runs_response="not json",
    )
    assert val == "true"
    val, _ = _run_detect(
        tmp_path, event_name="push", raw_compare_response="this is not json",
    )
    assert val == "true"


def test_detect_push_with_runtime_file_builds(tmp_path):
    for filename in ("VERSION", "docs/foo.md", "README.md", "app.py"):
        val, _ = _run_detect(
            tmp_path, event_name="push", files=[filename],
        )
        assert val == "true", f"{filename} must keep build_docker=true"


# ---------------------------------------------------------------------------
# docker-compose.yml — the server stack
# ---------------------------------------------------------------------------

def test_compose_uses_published_image_not_local_build():
    """The server pulls the published image; it never builds locally.

    A `build:` key would make `docker compose up` compile code checked out
    on the server — bypassing CI's test gate entirely. The image key is
    the whole deal.
    """
    compose = _read("docker-compose.yml")
    assert f"image: {IMAGE}" in compose, (
        "compose must reference the published GHCR image"
    )
    assert "build:" not in compose, (
        "compose must not build locally — that would skip the CI test gate"
    )


def test_compose_maps_host_port_9967():
    """The app is reachable on the server at http://<server>:9967."""
    compose = _read("docker-compose.yml")
    assert '"9967:5000"' in compose, "compose must map 9967:5000"


def test_compose_mounts_persistent_volume():
    """The SQLite ledger must survive every image update.

    A container's filesystem is thrown away when its image is replaced —
    without a volume, every `docker compose up` after an update would wipe
    the transactions. The named volume `portfoliarr-data` is mounted over
    /app/instance (where db.py puts portfolio.db) and must also be
    DECLARED as a top-level volume so Docker creates it.
    """
    compose = _read("docker-compose.yml")
    assert "portfoliarr-data:/app/instance" in compose, (
        "compose must mount portfoliarr-data over /app/instance"
    )
    # The mount line alone would satisfy a substring check, so require the
    # actual top-level declaration: a line that is exactly
    # `  portfoliarr-data:` (two-space indent under the top-level
    # `volumes:` key, no dash). Without it Docker never creates the volume.
    assert re.search(r"(?m)^  portfoliarr-data:\s*$", compose), (
        "the named volume must be declared under the top-level volumes: key"
    )


def test_compose_sets_timezone():
    """The container must run in the user's timezone, not UTC.

    app.py uses date.today() (e.g. labelling today's chart bar). A UTC
    container flips "today" several hours early/late relative to
    America/Toronto — the TZ env var fixes every date/time call at once.
    """
    compose = _read("docker-compose.yml")
    assert "TZ" in compose and "America/Toronto" in compose, (
        "compose must set TZ=America/Toronto"
    )


def test_compose_restarts_on_boot():
    """The container must come back after a server reboot or a crash —
    `restart: unless-stopped`, which also stays stopped if the USER
    deliberately stopped it (unlike `always`)."""
    compose = _read("docker-compose.yml")
    assert "restart: unless-stopped" in compose


def test_compose_bounds_local_log_retention():
    """Repeated upstream failures must not fill the home server's disk."""
    compose = _read("docker-compose.yml")
    assert re.search(r"(?m)^    logging:\s*$", compose)
    assert re.search(r"(?m)^      driver: json-file\s*$", compose)
    assert re.search(r'(?m)^        max-size: "10m"\s*$', compose)
    assert re.search(r'(?m)^        max-file: "3"\s*$', compose)
