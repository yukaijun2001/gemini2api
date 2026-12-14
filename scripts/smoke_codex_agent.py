"""Run `.venv/bin/python scripts/smoke_codex_agent.py` with an installed Codex CLI.

The gateway and CLI share a disposable environment with loopback-only networking.
No gateway lifespan, user configuration or external providers are used. The optional
--try-compact test requests one local update_plan to give the CLI a second turn.
It fails unless the client calls /responses/compact or requests and replays an
inline summary using the configured compact_prompt.
"""

import argparse
import asyncio
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path


MODEL = "gemini-pro"
QUESTION = "Please say hello in a single word. Do not call any tools."
PLAN_QUESTION = "Plan a one-word greeting with update_plan, then say hello."
ANSWER = "Hello"
COMPACT_LIMIT = 4096


def _gateway(requests, generations, question, compact_marker, summary_marker):
    # Import only in the isolated process, after changing cwd: Settings reads
    # .env and data/settings-overrides.json on import, not on FastAPI startup.
    from fastapi import Depends, FastAPI, Response

    from app.core.auth import verify_api_key
    from app.core.model_mapping import ModelMapping
    from app.routers import responses

    app = FastAPI(openapi_url=None, dependencies=[Depends(verify_api_key)])
    app.state.model_mapping = ModelMapping()
    app.include_router(responses.router, prefix="/v1")

    @app.middleware("http")
    async def observe(request, call_next):
        if len(requests) >= 6:
            return Response(status_code=400)
        # Do not read, transform, or print the request body. Any content encoding
        # must work through the real route, not a smoke-test-only decoder.
        entry = {
            "path": request.scope["path"],
            "encoding": request.headers.get("content-encoding", "identity"),
            "bytes": int(request.headers.get("content-length", 0)),
        }
        requests.append(entry)
        response = await call_next(request)
        entry["status"] = response.status_code
        entry["sse"] = response.headers.get("content-type", "").startswith("text/event-stream")
        if "x-context-estimated-tokens" in response.headers:
            entry["estimated_tokens"] = int(response.headers["x-context-estimated-tokens"])
            entry["gateway_compacted"] = response.headers.get("x-context-compacted") == "true"
        return response

    async def generate(prompt, model, *args, **kwargs):
        entry = {"chars": len(prompt), "model_ok": model == MODEL}
        if not generations:
            entry["turn_ok"] = prompt.endswith(question)
        generations.append(entry)
        if compact_marker:
            # The marker only exists in the CLI config, never in user input or
            # the model's first reply. A second marker proves summary replay.
            entry["compact_request"] = compact_marker in prompt
            entry["summary_replayed"] = summary_marker in prompt
            if entry["compact_request"]:
                return {"text": f"{summary_marker}: The greeting is planned. Reply with one word."}
            if len(generations) == 1:
                plan = {"plan": [{"step": "Choose the greeting", "status": "completed"}]}
                call = {"name": "update_plan", "arguments": plan}
                return {"text": json.dumps({"status": "tool_use", "tool_calls": [call]})}
        return {"text": ANSWER}

    async def generate_stream(*args, **kwargs):
        yield {"type": "final", **await generate(*args, **kwargs)}

    responses.gemini_client.generate = generate
    responses.gemini_client.generate_stream = generate_stream
    return app


async def _smoke(cli: str, try_compact: bool) -> bool:
    import uvicorn

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    logging.disable(logging.CRITICAL)
    requests, generations = [], []
    question = PLAN_QUESTION if try_compact else QUESTION
    compact_marker = f"CLIENT_COMPACT_SMOKE_{uuid.uuid4().hex}" if try_compact else None
    summary_marker = f"SUMMARY_SMOKE_{uuid.uuid4().hex}"
    app = _gateway(requests, generations, question, compact_marker, summary_marker)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        port = sock.getsockname()[1]
        home = Path(os.environ["CODEX_HOME"])
        (home / "config.toml").write_text(
            """cli_auth_credentials_store = "file"
approval_policy = "never"
web_search = "disabled"
check_for_update_on_startup = false
[analytics]
enabled = false
[features]
shell_snapshot = false
""",
            encoding="utf-8",
        )
        # Exercise the actual shipped profile without touching a user's config.
        template = Path(__file__).resolve().parents[1] / "examples/gemini-gateway.config.toml"
        profile = template.read_text(encoding="utf-8").replace("127.0.0.1:10006", f"127.0.0.1:{port}")
        profile = profile.replace("gemini-4-neon", MODEL)
        if try_compact:
            profile = profile.replace(
                "model_auto_compact_token_limit = 24000", f"model_auto_compact_token_limit = {COMPACT_LIMIT}"
            )
            profile = f'compact_prompt = "{compact_marker}"\n' + profile
        (home / "gemini-gateway.config.toml").write_text(profile, encoding="utf-8")
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_config=None, access_log=False, ws="none"))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        output = Path("last-message.txt")
        command = [
            cli,
            "exec",
            "--profile",
            "gemini-gateway",
            "--ephemeral",
            "--skip-git-repo-check",
            "--ignore-rules",
            "--sandbox",
            "read-only",
            "--output-last-message",
            str(output),
            "-",
        ]
        try:
            result = await asyncio.to_thread(
                subprocess.run,
                command,
                input=question.encode(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
            )
            exit_code = result.returncode
        except subprocess.TimeoutExpired:
            exit_code = "timeout"
        finally:
            server.should_exit = True
            await task

    success = (
        exit_code == 0
        and any(r["path"] == "/v1/responses" and r.get("status") == 200 and r["sse"] for r in requests)
        and len(generations) > 0
        and generations[0]["turn_ok"]
        and all(g["model_ok"] for g in generations)
        and output.exists()
        and output.read_text(encoding="utf-8").strip() == ANSWER
    )
    report = {"requests": requests, "generations": generations, "cli_exit": exit_code}
    if try_compact:
        remote = any(r["path"] == "/v1/responses/compact" and r.get("status") == 200 for r in requests)
        inline = any(g["compact_request"] for g in generations[1:])
        replayed = any(g["summary_replayed"] for g in generations[2:])
        report.update(compact_limit=COMPACT_LIMIT, compact_seen=remote or inline, summary_replayed=replayed)
        success = success and (remote or (inline and replayed))
    report["success"] = success
    print(json.dumps(report))
    return success


def _sandbox():
    if sys.platform == "darwin" and shutil.which("sandbox-exec"):
        return [
            "sandbox-exec",
            "-p",
            """(version 1)(allow default)(deny network*)
            (allow network-bind network-inbound (local tcp "localhost:*"))
            (allow network-outbound (remote tcp "localhost:*"))""",
        ]
    if sys.platform == "linux" and shutil.which("unshare") and shutil.which("ip"):
        return ["unshare", "--user", "--map-root-user", "--net", "sh", "-ec", 'ip link set lo up; exec "$@"', "sh"]
    raise SystemExit("Loopback isolation unavailable: need macOS sandbox-exec or Linux unshare and ip")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--try-compact", action="store_true", help="Require proof of automatic client compaction")
    options = parser.parse_args()
    cli = shutil.which("codex")
    if not cli:
        raise SystemExit("Codex CLI not installed")
    cli = os.path.abspath(cli)
    with tempfile.TemporaryDirectory(prefix="g2a-codex-") as tmp:
        home = Path(tmp).resolve()
        for name in ("codex", "work", "tmp"):
            (home / name).mkdir()
        env = {
            "PATH": f"/usr/bin:/bin:/usr/sbin:/sbin:{Path(cli).parent}",
            "HOME": str(home),
            "CODEX_HOME": str(home / "codex"),
            "TMPDIR": str(home / "tmp"),
            "API_KEY": "sk-local-smoke-only",
            "GEMINI2API_API_KEY": "sk-local-smoke-only",
            "LOG_LEVEL": "critical",
            "VERSION_SYNC_ENABLED": "false",
            "USAGE_STATS_ENABLED": "false",
        }
        # No environment switch or public CLI option may enter the worker
        # directly: it creates config.toml and assumes an empty temporary HOME.
        worker = (
            "import asyncio, runpy, sys; "
            "smoke = runpy.run_path(sys.argv[1])['_smoke']; "
            "sys.exit(0 if asyncio.run(smoke(sys.argv[2], sys.argv[3] == '1')) else 1)"
        )
        command = [
            *_sandbox(),
            sys.executable,
            "-I",
            "-B",
            "-c",
            worker,
            str(Path(__file__).resolve()),
            cli,
            "1" if options.try_compact else "0",
        ]
        return subprocess.run(command, env=env, cwd=home / "work").returncode


if __name__ == "__main__":
    sys.exit(main())
