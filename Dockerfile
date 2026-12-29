# VNPT AI Hackathon 2026 Track 2 Round 2 (Private) runtime harness image.
# Single clean runtime stage so both `docker build --platform linux/amd64 -t harness:v1 .`
# and legacy `DOCKER_BUILDKIT=0` builds from code.zip succeed without test-only files.
FROM --platform=linux/amd64 python:3.12-slim-bookworm
WORKDIR /harness
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUTF8=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/harness \
    HOME=/tmp
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt \
    && python -m pip check
COPY team_agent/ /harness/team_agent/
COPY submission.json /harness/submission.json
RUN find /harness -type d -name __pycache__ -exec rm -rf {} + \
    && find /harness -name '*.pyc' -delete \
    && chmod -R a+rX /harness
USER 65534:65534
CMD ["python", "-c", "import importlib.metadata, platform, os; from team_agent.agent import TeamAgent; print('OK', platform.python_version(), 'harbor', importlib.metadata.version('harbor')); print(platform.machine(), os.getcwd())"]
