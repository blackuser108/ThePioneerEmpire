# Build, Dependencies, and Smoke Guide (Plan §3.1 / §4.1 / E0)

Scope: `Dockerfile`, `.dockerignore`, `requirements-*.txt`. Never modify or rebuild kit task Dockerfiles (`kit/tasks/*/environment/Dockerfile`).

## 1. Host Build Blocker (Verified 2026-12-24)

Current Windows host cannot execute Docker build, runtime `pip install harbor==0.27.0`, or `track2 doctor`:

| Check | Observed on Host | Kit / Plan §3.1 Requirement | Status |
|---|---|---|---|
| OS / Arch | Windows NT 10.0.26300 (AMD64) | Linux x86_64 or Windows + WSL | BLOCKER |
| WSL | `wsl.exe` present; `wsl --status` -> `The Windows Subsystem for Linux is not installed.` | Installed WSL distro | BLOCKER |
| Docker / Compose / Buildx | `docker`, `docker-compose`, `podman` -> NOT FOUND | `docker info`, `docker compose version`, `docker buildx version` | BLOCKER |
| RAM | 15.71 GB | >= 8 GB | OK |
| Disk Free | `C:` 23.55 GB (`D:` 194.17 GB) | >= 30 GB on kit/Docker volume | WARN (`C:` < 30 GB) |
| Python 3.12 (`uv`) | `cpython-3.12.15` via `uv 0.12.24` | Python >= 3.12 | OK |
| `harbor==0.27.0` offline cache | Missing (`uv/cache` has `harbor.lock` only) | `harbor==0.27.0` wheel | BLOCKER (offline) |

## 2. Docker Targets (`offline` vs `runtime`)

- Both targets run as non-root `USER 65534:65534` with `HOME=/tmp`, `PYTHONDONTWRITEBYTECODE=1`, `PYTHONUTF8=1`.
- `.dockerignore` uses allowlist-first rules plus explicit exclusions for `.env*`, `*keys*.json`, `*.pem`, `*.key`, `.session`, `.gui_token`, `.git/`, `.shared-memory/`, `vnptai-track2-kit*/`, `kit/`, `tasks/`, `jobs/`, `*.zip`, `graphify-out/`, `__pycache__/`.
- `offline` is the final (default) target so plan §4.1 commands work unchanged. Requires BuildKit/Buildx (already required by `track2 doctor`) so `--target offline` skips `runtime`.

### Offline Check Target (default, no network, no keys)

```bash
docker build --no-cache -t pioneer-check:local .
# Equivalent explicit target:
docker build --no-cache --target offline -t pioneer-check:local .

docker run --rm --network none pioneer-check:local
docker run --rm --network none pioneer-check:local python demo.py
docker run --rm --network none pioneer-check:local python -m pip inspect
```

Check discovered test count: `python -m unittest discover -s . -v` recurses into `tests/` only when `tests/__init__.py` and subpackage `__init__.py` files exist after merging A–E.

### Runtime Target (`harbor==0.27.0`, no tests/demo/kit/secrets)

```bash
docker build --no-cache --target runtime -t pioneer-runtime:local .
docker run --rm --network none pioneer-runtime:local
# Post-merge strict check (after A is merged):
docker run --rm --network none pioneer-runtime:local python -c "import importlib.metadata, inspect; from team_agent.agent import TeamAgent; assert importlib.metadata.version('harbor') == '0.27.0'; print(inspect.getfile(TeamAgent))"
docker run --rm --network none pioneer-runtime:local python -m pip check
docker run --rm --network none pioneer-runtime:local python -m pip inspect
```

Verify excluded paths are absent in both images:

```bash
docker run --rm --network none pioneer-runtime:local python -c "import os; bad=['.git','.env','api-keys.json','kit','tasks','jobs','graphify-out','tests','demo.py']; assert not [p for p in bad if os.path.exists(p)], bad; print('clean')"
```

## 3. Dependency & License Matrix

| File | Package / Spec | Direct License (SPDX) | Compatibility vs `harbor==0.27.0` |
|---|---|---|---|
| `requirements-check.txt` | `pydantic==2.14.3` | MIT | OK (`harbor==0.27.0` requires `pydantic>=2.14.0`, `requires-python>=3.12`) |
| `requirements-check.txt` | `pydantic-core==2.50.4` | MIT | OK |
| `requirements-check.txt` | `annotated-types==0.8.0` | MIT | OK |
| `requirements-check.txt` | `typing-extensions==4.16.0` | PSF-2.0 | OK (`openai` requires `<5,>=4.14`) |
| `requirements-check.txt` | `typing-inspection==0.4.5` | MIT | OK |
| `requirements-dev.txt` | `pydantic>=2.14,<3` | MIT | OK (aligned with Harbor floor) |
| `requirements-runtime.txt` | `harbor==0.27.0` | Apache-2.0 | Exact match to `kit/pyproject.toml` & `kit/track2/cli.py` |
| `requirements-runtime.txt` | `openai>=2.0` | Apache-2.0 | Matches `harbor[computer-1]` & plan §3.1.7; resolve transitive bounds with `pip check` |

Do not edit `kit/pyproject.toml` to resolve conflicts. Run `python -m pip inspect` inside Linux `runtime` image to archive full transitive license list before Private submission.

## 4. Clean Linux/WSL Kit Smoke (Plan §3.1 & §7.1 E0/E1)

Keep source repo `R` and kit `K` in separate directories. Use separate venvs for source tests vs kit runtime.

```bash
# In K (kit directory with track2.json and private .env.team outside Git):
python3.12 -m venv .venv && . .venv/bin/activate
python -m pip install . && python -m pip check
python -c "import importlib.metadata as m; assert m.version('harbor') == '0.27.0'"

# Verify TeamAgent import from clean SHA at R while standing in K:
export PYTHONPATH="$R${PYTHONPATH:+:$PYTHONPATH}"
python -c "from team_agent.agent import TeamAgent; import inspect; print(inspect.getfile(TeamAgent))"

# Host/gateway/image check (after orchestrator provisions K/.env.team):
track2 doctor
```

## 5. Harbor `0.27.0` & Kit Source Audit vs Phiếu A (`build/A-1` @ `1665cec`)

Audited against `harbor-framework/harbor` tag `v0.27.0` source + `vnptai-track2-kit-public-100/kit` (`README.md`, `pyproject.toml`, `track2/cli.py`, `track2/pack.py`).

| Area | Harbor `0.27.0` / Kit Source Contract | Phiếu A (`build/A-1` @ `1665cec`) | Severity / Fix Needed in A |
|---|---|---|---|
| `MODEL_CONNECTION` & `capabilities` | `harbor/agents/base.py:165-171,254-257` + `kit/README.md`: must declare `MODEL_CONNECTION = Terminus2.MODEL_CONNECTION` and `capabilities = AgentCapabilities(base_url=True)`. Otherwise `BaseAgent.__init__` raises `ValueError("does not support inference connection overrides")` and `parse_options` raises `ValueError("does not support base_url.")` when `track2` passes `--base-url`, `--api-key-name`, `--api-format`. | `TeamAgent` declares neither `MODEL_CONNECTION` nor `capabilities`. | **CRITICAL**: crashes on instantiation under `track2 run` / `track2 batch run`. Add both per `kit/README.md`. |
| `BaseAgent` abstract methods & `setup()` | `harbor/agents/base.py:678-697`: 4 abstract methods: `@staticmethod def name() -> str`, `def version(self) -> str \| None`, `async def setup(self, environment: BaseEnvironment) -> None`, `async def run(self, instruction, environment, context) -> None`. | Missing `name()` and `version()`. `setup(self)` omits `environment` argument. | **CRITICAL**: `TypeError` on class instantiation (missing abstract methods) and `TypeError` when Harbor calls `await agent.setup(environment)`. |
| `self.model_connection` | `harbor/agents/agent_auth_resolution.py` (`ResolvedModelConnection`): dataclass with `api_key`, `resolved_base_url` (`execution_base_url`), `model_id`, `provider`, `env`. NOT an OpenAI client. `kit/README.md` + plan §3.1.7 expect creating `AsyncOpenAI(api_key=..., base_url=...)`. | `harbor_adapter.py:103` calls `self.model_connection.chat.completions.create(...)` directly. | **CRITICAL**: `AttributeError: 'ResolvedModelConnection' object has no attribute 'chat'`. Instantiate `AsyncOpenAI` from `resolved_base_url`/`execution_base_url` + `api_key` (keep duck-typed fake client seam for offline tests). |
| `environment.exec` | `harbor/environments/base.py:1445-1452`: `async def exec(self, command: str, cwd=None, env=None, timeout_sec: int \| None = None, user=None) -> ExecResult` (`stdout`, `stderr`, `return_code`). | `harbor_adapter.py:73` calls `self.environment.exec(command, timeout_ms=left)`. Return unpacking (`return_code`, `stdout`, `stderr`) matches `ExecResult`. | **CRITICAL**: `TypeError: unexpected keyword argument 'timeout_ms'`. Pass `timeout_sec=max(1, math.ceil(left / 1000))` (preserve fake-env fallback only if needed for tests). |
| `BaseAgent` import path | Canonical: `from harbor.agents.base import AgentCapabilities, BaseAgent` and `from harbor.agents.terminus_2.terminus_2 import Terminus2`. | Tries `harbor.agents.base_agent` first, falls back to `harbor.agents.base`. | Minor: import directly from `harbor.agents.base` (and `Terminus2` with offline fallback). |
| `AgentContext` & `logs_dir` | `logs_dir: Path` is set on `self.logs_dir` by `BaseAgent.__init__`. `context: AgentContext` (`harbor/models/agent/context.py`) carries token/cost reporting (`n_input_tokens`, `n_output_tokens`, `model_usage`, `metadata`), not `logs_dir`. | Reads `self.logs_dir` (good), falls back to `context.logs_dir`, does not populate `AgentContext` usage fields. | Minor: populate `context.n_input_tokens`/`n_output_tokens` for Harbor reporting. |
| `trajectory.json` | `kit/track2/pack.py:70` checks `<trial>/agent/trajectory.json` (maps to `self.logs_dir/trajectory.json`). `kit/README.md` requires response content + response `id` per step. Harbor `ATIF-v1.8` (`harbor/models/trajectories/trajectory.py`) is only enforced if `capabilities.atif=True`. | Writes atomic `{"version":"2.1","events":[...]}` with `response_id`, `response`, `usage` to `self.logs_dir/trajectory.json`. | Compatible with kit while `capabilities.atif=False`. Do **not** set `atif=True` unless migrating schema to ATIF-v1.8. |
| `INFRA_ERRORS` retry | `kit/track2/cli.py:42`: retries `ServiceUnavailableError`, `InternalServerError`, `APIConnectionError`, `RateLimitError` up to 2x. | Re-raises non-timeout/non-quota gateway exceptions preserving class names. | Compatible; verify `openai` SDK exception names map cleanly on live gateway. |
