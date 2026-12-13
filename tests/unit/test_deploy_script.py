"""Exercise one-click deploy with local Git and a fake Docker executable."""

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(
    os.name != "posix" or not shutil.which("git") or not shutil.which("bash"),
    reason="deploy.sh requires Bash and Git on a Unix-like host",
)


def _git(cwd, env, *args):
    result = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@dataclass
class Deployment:
    upstream: Path
    checkout: Path
    caller: Path
    docker_log: Path
    env: dict

    def advance_upstream(self):
        (self.upstream / "VERSION").write_text("next\n", encoding="utf-8")
        _git(self.upstream, self.env, "commit", "-qam", "new upstream version")
        return _git(self.upstream, self.env, "rev-parse", "HEAD")

    def run(self, *args, fail_at=""):
        return subprocess.run(
            [str(self.checkout / "deploy.sh"), *args], cwd=self.caller,
            env={**self.env, "DEPLOY_TEST_FAIL_DOCKER": fail_at},
            capture_output=True, text=True, timeout=30,
        )

    def docker_calls(self):
        if not self.docker_log.exists():
            return []
        return [json.loads(line) for line in self.docker_log.read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def deployment(tmp_path):
    caller = tmp_path / "operator directory"
    caller.mkdir()
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    checkout = tmp_path / "deployment checkout"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker_log = tmp_path / "docker.jsonl"
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("GIT_", "COMPOSE_", "DOCKER_", "DEPLOY_")) and key not in {"API_KEY", "ADMIN_API_KEY"}
    }
    env.update(
        PATH=f"{bin_dir}{os.pathsep}{env['PATH']}",
        GIT_ALLOW_PROTOCOL="file",
        GIT_AUTHOR_NAME="Deploy Test",
        GIT_AUTHOR_EMAIL="deploy@example.test",
        GIT_COMMITTER_NAME="Deploy Test",
        GIT_COMMITTER_EMAIL="deploy@example.test",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
        DEPLOY_TEST_DOCKER_LOG=str(docker_log),
    )
    docker = bin_dir / "docker"
    docker.write_text(
        '#!/usr/bin/env python3\n'
        'import json, os, sys\n'
        'args = sys.argv[1:]\n'
        'with open(os.environ["DEPLOY_TEST_DOCKER_LOG"], "a", encoding="utf-8") as log:\n'
        '    log.write(json.dumps([os.getcwd(), args]) + "\\n")\n'
        'if os.environ.get("DEPLOY_TEST_FAIL_DOCKER") in args:\n'
        '    sys.exit(42)\n',
        encoding="utf-8",
    )
    docker.chmod(0o755)

    for name in ("deploy.sh", "docker-compose.yml", "docker-compose.deploy.yml", "Dockerfile", ".gitignore"):
        shutil.copy2(ROOT / name, upstream / name)
    (upstream / "VERSION").write_text("initial\n", encoding="utf-8")
    _git(upstream, env, "init", "-q")
    _git(upstream, env, "symbolic-ref", "HEAD", "refs/heads/deployment")
    _git(upstream, env, "add", ".")
    _git(upstream, env, "commit", "-qm", "initial version")
    _git(caller, env, "clone", "-q", str(upstream), str(checkout))
    return Deployment(upstream, checkout, caller, docker_log, env)


def _deployment_stages(calls):
    return [stage for _, args in calls for stage in ("config", "build", "up") if stage in args]


def test_deploy_fast_forwards_from_another_directory_and_keeps_panel_data(deployment):
    expected_head = deployment.advance_upstream()
    settings = deployment.checkout / "data" / "settings-overrides.json"
    settings.parent.mkdir()
    settings.write_text('{"max_retries": 7}\n', encoding="utf-8")

    result = deployment.run()

    assert result.returncode == 0, result.stdout + result.stderr
    assert _git(deployment.checkout, deployment.env, "rev-parse", "HEAD") == expected_head
    assert (deployment.checkout / "VERSION").read_text(encoding="utf-8") == "next\n"
    assert settings.read_text(encoding="utf-8") == '{"max_retries": 7}\n'
    assert not (deployment.checkout / ".env").exists()
    assert not list(deployment.caller.iterdir())

    calls = deployment.docker_calls()
    assert _deployment_stages(calls) == ["config", "build", "up"]
    cwd, build = next((cwd, args) for cwd, args in calls if "build" in args)
    assert Path(cwd).resolve() == deployment.checkout.resolve()
    assert build[-1] == "gemini2api"
    up = next(args for _, args in calls if "up" in args)
    assert {"--wait", "--no-build"} <= set(up)
    assert up[up.index("--pull") + 1] == "never"
    assert up[-1] == "gemini2api"
    assert ":10006/" in result.stdout


def test_show_key_does_not_pull_or_rebuild(deployment):
    head = _git(deployment.checkout, deployment.env, "rev-parse", "HEAD")
    deployment.advance_upstream()

    result = deployment.run("--show-key")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _git(deployment.checkout, deployment.env, "rev-parse", "HEAD") == head
    calls = deployment.docker_calls()
    assert _deployment_stages(calls) == []
    assert calls[-1][1][-3:] == ["gemini2api", "cat", "/app/data/.bootstrap-api-key"]


def test_show_key_prefers_the_active_env_key(deployment):
    (deployment.checkout / ".env").write_text("API_KEY=sk-existing-key\n", encoding="utf-8")

    result = deployment.run("--show-key")

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "sk-existing-key"
    assert not any("exec" in args for _, args in deployment.docker_calls())


def test_deploy_refuses_to_overwrite_dirty_checkout(deployment):
    head = _git(deployment.checkout, deployment.env, "rev-parse", "HEAD")
    deployment.advance_upstream()
    version = deployment.checkout / "VERSION"
    version.write_text("local-only change\n", encoding="utf-8")

    result = deployment.run()

    assert result.returncode != 0
    assert version.read_text(encoding="utf-8") == "local-only change\n"
    assert _git(deployment.checkout, deployment.env, "rev-parse", "HEAD") == head
    assert _deployment_stages(deployment.docker_calls()) == []


def test_deploy_does_not_ship_local_only_commit(deployment):
    version = deployment.checkout / "VERSION"
    version.write_text("local-only commit\n", encoding="utf-8")
    _git(deployment.checkout, deployment.env, "commit", "-qam", "local-only version")

    result = deployment.run()

    assert result.returncode != 0
    assert version.read_text(encoding="utf-8") == "local-only commit\n"
    assert _deployment_stages(deployment.docker_calls()) == []


@pytest.mark.parametrize("fail_at, expected_stages", [
    ("info", []),
    ("build", ["config", "build"]),
    ("up", ["config", "build", "up"]),
])
def test_deploy_propagates_docker_failures(deployment, fail_at, expected_stages):
    result = deployment.run(fail_at=fail_at)

    assert result.returncode != 0
    assert _deployment_stages(deployment.docker_calls()) == expected_stages
