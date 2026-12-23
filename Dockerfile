# Multi-target build (plan.md §3.1, §4.1). Do not rebuild task Dockerfiles from the kit.
FROM python:3.12-slim AS base
WORKDIR /work
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUTF8=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/work \
    HOME=/tmp

# Runtime image: pinned harbor==0.27.0, runtime packages only, non-root.
FROM base AS runtime
COPY requirements-check.txt requirements-runtime.txt ./
RUN python -m pip install --no-cache-dir -r requirements-runtime.txt \
    && python -m pip check
COPY team_agent/ team_agent/
COPY evaluation/ evaluation/
USER 65534:65534
CMD ["python", "-c", "import importlib.metadata, team_agent.agent as a; print('harbor=' + importlib.metadata.version('harbor'), 'agent=' + (getattr(a, 'TeamAgent', None).__name__ if hasattr(a, 'TeamAgent') else 'pending-merge'))"]

# Stage optional tests/ so offline target builds both before and after tests/ is merged.
FROM base AS offline-tests
RUN mkdir -p /stage/tests
COPY . /ctx/
RUN if [ -d /ctx/tests ]; then cp -a /ctx/tests/. /stage/tests/; fi

# Offline check image (default target for `docker build -t pioneer-check:local .`).
FROM base AS offline
COPY requirements-check.txt ./
RUN python -m pip install --no-cache-dir -r requirements-check.txt \
    && python -m pip check
COPY team_agent/ team_agent/
COPY evaluation/ evaluation/
COPY README.md demo.py test_*.py ./
COPY --from=offline-tests /stage/tests/ tests/
USER 65534:65534
CMD ["python", "-m", "unittest", "discover", "-s", ".", "-v"]
