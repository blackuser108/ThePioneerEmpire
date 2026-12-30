#!/usr/bin/env bash
set -euo pipefail

IMAGE_TAG="${IMAGE_TAG:-harness:v1}"
OUT_DIR="${OUT_DIR:-dist}"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

mkdir -p "$OUT_DIR"
rm -f "$OUT_DIR/image.tar.gz" "$OUT_DIR/code.zip"

echo "[1/5] Cleaning local __pycache__ / *.pyc inside team_agent..."
find team_agent -type d -name __pycache__ -exec rm -rf {} +
find team_agent -name '*.pyc' -delete

echo "[2/5] Building ${IMAGE_TAG} (linux/amd64, default runtime stage)..."
docker build --platform linux/amd64 -t "$IMAGE_TAG" .

echo "[3/5] Running BTC page-7 read-only sandbox self-check..."
docker run --rm --network none --read-only --user 65534:65534   --tmpfs /tmp:size=1g --tmpfs /work:size=1g -e HOME=/work   --cap-drop ALL --security-opt no-new-privileges   --memory 4g --cpus 2 -e LITELLM_LOCAL_MODEL_COST_MAP=True   "$IMAGE_TAG" python -c "import importlib.metadata, platform, os; import team_agent.agent; print('OK', platform.python_version(), 'harbor', importlib.metadata.version('harbor')); print(platform.machine(), os.getcwd())"

echo "[4/5] Exporting ${OUT_DIR}/image.tar.gz and ${OUT_DIR}/code.zip..."
docker save "$IMAGE_TAG" | gzip -1 > "$OUT_DIR/image.tar.gz"

PYTHONDONTWRITEBYTECODE=1 python3 - <<'PY'
import hashlib, os, pathlib, re, subprocess, sys, zipfile

out_dir = pathlib.Path(os.environ.get("OUT_DIR", "dist"))
code_zip = out_dir / "code.zip"
image_tag = os.environ.get("IMAGE_TAG", "harness:v1")

include_files = ["Dockerfile", ".dockerignore", "requirements.txt", "submission.json", "README.md", "bao_cao_ky_thuat.pdf"]
for req_f in ("submission.json", "Dockerfile", "requirements.txt", "README.md", "bao_cao_ky_thuat.pdf"):
    if not pathlib.Path(req_f).is_file():
        raise SystemExit(f"MISSING MANDATORY BTC FILE: {req_f}")
include_dirs = ["team_agent"]
secret_re = re.compile(rb"(sk-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|BEGIN [A-Z ]*PRIVATE KEY|api_key\s*=\s*[\x27\x22][^\x27\x22]{16,}[\x27\x22])")

zip_hashes = {}
with zipfile.ZipFile(code_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
    for rel in include_files:
        p = pathlib.Path(rel)
        if p.is_file():
            data = p.read_bytes()
            if secret_re.search(data):
                raise SystemExit(f"SECRET DETECTED in {rel}")
            zf.writestr(rel, data)
    for d in include_dirs:
        for p in sorted(pathlib.Path(d).rglob("*")):
            if not p.is_file():
                continue
            if "__pycache__" in p.parts or p.suffix in (".pyc", ".pyo"):
                raise SystemExit(f"FORBIDDEN BYTECODE FILE: {p}")
            rel = p.as_posix()
            data = p.read_bytes()
            if secret_re.search(data):
                raise SystemExit(f"SECRET DETECTED in {rel}")
            zf.writestr(rel, data)
            if rel.startswith("team_agent/"):
                zip_hashes[rel] = hashlib.sha256(data).hexdigest()

# Verify 100% SHA-256 parity against /harness/team_agent inside the built Docker image.
img_script = (
    "import hashlib, json, pathlib; "
    "root=pathlib.Path('/harness'); "
    "out={p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() "
    "for p in sorted((root/'team_agent').rglob('*')) if p.is_file()}; "
    "print(json.dumps(out))"
)
raw = subprocess.check_output(
    ["docker", "run", "--rm", "--network", "none", image_tag, "python", "-c", img_script],
    text=True,
)
import json
img_hashes = json.loads(raw)

if zip_hashes != img_hashes:
    only_zip = sorted(set(zip_hashes) - set(img_hashes))
    only_img = sorted(set(img_hashes) - set(zip_hashes))
    diff = sorted(k for k in set(zip_hashes) & set(img_hashes) if zip_hashes[k] != img_hashes[k])
    raise SystemExit(f"PARITY MISMATCH: only_zip={only_zip} only_img={only_img} diff={diff}")

img_bytes = (out_dir / "image.tar.gz").stat().st_size
zip_bytes = code_zip.stat().st_size
if img_bytes > 2 * 1024**3:
    raise SystemExit(f"image.tar.gz exceeds 2GB: {img_bytes}")
if zip_bytes > 1024**3:
    raise SystemExit(f"code.zip exceeds 1GB: {zip_bytes}")

print(f"PARITY OK: {len(zip_hashes)} files under team_agent/ match SHA-256 exactly.")
print(f"SIZES OK: image.tar.gz={img_bytes/1024/1024:.1f}MB code.zip={zip_bytes/1024:.1f}KB")
PY

echo "[5/5] SHA-256 checksums:"
sha256sum "$OUT_DIR/image.tar.gz" "$OUT_DIR/code.zip"
