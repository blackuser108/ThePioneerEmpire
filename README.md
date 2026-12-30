# ThePioneerEmpire — VNPT AI Hackathon 2026 (Track 2: The Builder)

Harness nộp Vòng 2 (Private Test) cho cuộc thi **VNPT AI Hackathon – Sovereign Intelligence, Now! (Track 2: The Builder)**.

- **Entrypoint (`submission.json`):** `team_agent.agent:TeamAgent`
- **Kiến trúc image:** `linux/amd64` (`python:3.12-slim-bookworm`, `harbor==0.27.0`, `WORKDIR /harness`, chạy non-root `uid 65534`)
- **Báo cáo kỹ thuật:** `bao_cao_ky_thuat.pdf` (đặt tại gốc `code.zip`)

---

## 1. Cách dựng Docker image từ mã nguồn

Chạy trên Linux hoặc WSL2 (Ubuntu) tại thư mục gốc chứa `Dockerfile`, `submission.json`, `requirements.txt` và `team_agent/`:

```bash
docker build --platform linux/amd64 -t harness:v1 .
```

## 2. Tự kiểm tra image theo môi trường Vòng 2 (BTC Mục 7)

Kiểm tra import `team_agent.agent:TeamAgent` trong sandbox không mạng, hệ thống tệp chỉ đọc (`--read-only`), người dùng `uid 65534`, 2 vCPU và 4 GB RAM:

```bash
docker run --rm --network none --read-only --user 65534:65534 \
  --tmpfs /tmp:size=1g --tmpfs /work:size=1g -e HOME=/work \
  --cap-drop ALL --security-opt no-new-privileges --memory 4g --cpus 2 \
  -e LITELLM_LOCAL_MODEL_COST_MAP=True --entrypoint python harness:v1 -c "
import importlib, importlib.metadata, platform
from harbor.agents.base import BaseAgent
m, c = 'team_agent.agent:TeamAgent'.split(':')
cls = getattr(importlib.import_module(m), c)
assert issubclass(cls, BaseAgent), 'lớp agent phải là lớp con BaseAgent'
print('OK', platform.python_version(), 'harbor', importlib.metadata.version('harbor'))
"

docker image inspect -f '{{.Architecture}} {{.Config.WorkingDir}}' harness:v1
```

Kết quả mong đợi:
- `OK 3.12.16 harbor 0.27.0`
- `amd64 /harness`

## 3. Xuất `image.tar.gz`, đóng gói `code.zip` và tính SHA-256

```bash
# Cách 1: Chạy script tự động (build + self-check + xuất dist/image.tar.gz & dist/code.zip + kiểm parity SHA-256)
bash scripts/pack_private.sh

# Cách 2: Xuất thủ công
docker save harness:v1 | gzip > dist/image.tar.gz
sha256sum dist/image.tar.gz dist/code.zip
```

## 4. Chạy bộ kiểm thử tự động (Unit Tests)

```bash
python3 -m unittest discover -s tests -t . -p "test_*.py" -q
```

## 5. Cấu trúc mã nguồn

- `submission.json` — Khai báo `{"agent_import_path": "team_agent.agent:TeamAgent"}`.
- `Dockerfile` & `requirements.txt` — Cấu hình dựng runtime image tối giản (`harbor==0.27.0`, `openai`, `pydantic`).
- `bao_cao_ky_thuat.pdf` — Báo cáo kỹ thuật Vòng 2 của đội `ThePioneerEmpire`.
- `team_agent/` — Mã nguồn harness:
  - `agent.py`, `contracts.py` — Lớp `TeamAgent(BaseAgent)` và hợp đồng giao tiếp tool v2.1.
  - `core/` — `harbor_adapter.py` (gọi gateway BTC, định tuyến `v-pro -> v-flash -> v-swift`, quản trị ngân sách), `hybrid.py` (`TaskProfile`, `RunState`, `compact()`), `prompts.py`, `domain_hints.py`, `screen.py`, `trajectory.py`.
  - `data/` — Thực thi Python/Excel/SQL/Linux sandbox và ghi/kiểm tra tệp an toàn.
  - `doc/` — Trích xuất text PDF và OCR đa phương thức theo lô qua `ctx.infer`.
  - `ui/` — Điều khiển HTTP/SPA, Xvfb (`DISPLAY=:99`) và `gui.local:8000` qua ảnh chụp màn hình & thao tác chuột/bàn phím.
  - `qa/` — Kiểm chứng độc lập tệp đầu ra và trạng thái giao diện.
