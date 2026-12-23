# N2: offline scaffold tests only. Replace test entrypoint for the official runtime.
FROM python:3.12-slim
WORKDIR /work
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUTF8=1
COPY requirements-check.txt .
RUN python -m pip install --no-cache-dir -r requirements-check.txt && python -m pip check
COPY team_agent/ team_agent/
COPY evaluation/ evaluation/
COPY README.md demo.py test_*.py ./
USER 65534:65534
CMD ["python", "-m", "unittest", "-v"]
