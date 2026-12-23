# Hướng dẫn cộng tác

## Nhánh và phạm vi phụ trách

Mỗi người làm việc trên nhánh được giao. Các phạm vi bên dưới là dự kiến; N1 điều phối mọi thay đổi dùng chung đến hợp đồng.

| Nhánh | Người | Phạm vi |
| --- | --- | --- |
| `feat/core` | N1 | `team_agent/agent.py`, `team_agent/core/`, `team_agent/contracts.py`, kiểm thử tích hợp và hợp đồng, Harbor, lời gọi model và trajectory. |
| `feat/data` | N2 | `team_agent/data/`, `tests/data/`, `Dockerfile`, `.dockerignore`, các tệp requirements, bộ kiểm tra tệp. |
| `feat/ui` | N3 | `team_agent/ui/`, `tests/ui/`, tự động hóa web và desktop, xác minh trạng thái và ngăn thao tác trùng lặp. |
| `feat/doc` | N4 | `team_agent/doc/`, `tests/doc/`, trích xuất PDF và hình ảnh. |
| `feat/evaluation` | N4 | `team_agent/qa/`, `evaluation/`, `tests/qa/`, `tests/evaluation/`, benchmarks và hạch toán token. |

N1 phối hợp thay đổi hợp đồng dùng chung với cả nhóm. Mỗi người tự chạy và kiểm tra các module mình phụ trách. Mọi PR nhắm vào `main`; không push trực tiếp lên `main`.

## Bắt đầu và đồng bộ nhánh

Thay `<OWNER>` bằng chủ sở hữu repo đã được nhóm cung cấp; không tự đoán GitHub handle.

```bash
git clone https://github.com/<OWNER>/ThePioneerEmpire.git
cd ThePioneerEmpire
git fetch origin
git switch main
git pull --ff-only origin main
git switch feat/core
git merge origin/main
git push -u origin feat/core
gh pr create --base main --head feat/core --fill
```

Thay `feat/core` bằng nhánh được giao. Lặp lại fetch và đồng bộ `origin/main` trước khi bắt đầu việc mới; giải quyết xung đột trên nhánh cá nhân, không trên `main`. Nếu PR đã tồn tại, chỉ cần push commit mới lên nhánh PR đó.

## Kiểm thử và pull request

Sau khi chủ repo nhập scaffold v2.1 vào thư mục gốc, dùng Python 3.12 và chạy:

```bash
python -m pip install -r requirements-check.txt
python -m unittest -v
python demo.py
```

Ghi trong PR các lệnh đã chạy, kết quả thực tế, một trường hợp thành công và một trường hợp thất bại; nêu rõ mock hay live và các dependency liên quan. Kiểm thử dùng dữ liệu tổng hợp, không phải điểm số thi đấu. Trước khi gửi PR, xác nhận không đưa secrets vào diff.

## Các bước của chủ repo sau PR thiết lập

1. Merge PR thiết lập này.
2. Trong một PR riêng, nhập **nội dung** của `team-track2-v2.1` vào thư mục gốc; không lồng thêm thư mục scaffold.
3. Kiểm tra CI sau khi nhập scaffold; chỉ tiếp tục khi CI thành công.
4. Merge PR nhập scaffold.
5. Mở **Actions → Bootstrap branches → Run workflow** trên `main`. Workflow không tự chạy trong PR thiết lập này.

Nếu Actions không có quyền ghi, sau khi scaffold đã được nhập và PR đã merge, có thể tạo các nhánh còn thiếu an toàn từ `origin/main` bằng PowerShell. Lệnh push thông thường không ghi đè nhánh đã tồn tại:

```powershell
git fetch origin
git switch main
git pull --ff-only origin main
$branches = @("feat/core", "feat/data", "feat/ui", "feat/doc", "feat/evaluation")
foreach ($branch in $branches) {
    $remote = git ls-remote --heads origin $branch
    $status = $LASTEXITCODE
    if ($status -eq 0 -and $remote) {
        Write-Host "Đã tồn tại trên origin, giữ nguyên: $branch"
        continue
    }
    if ($status -ne 2) {
        throw "Không thể kiểm tra nhánh từ xa: $branch"
    }
    git show-ref --verify --quiet "refs/heads/$branch"
    if ($LASTEXITCODE -eq 0) {
        Write-Host "Đã có nhánh local; bỏ qua để tránh ghi đè: $branch"
        continue
    }
    git branch $branch origin/main
    if ($LASTEXITCODE -ne 0) { throw "Không tạo được nhánh: $branch" }
    git push origin $branch
    if ($LASTEXITCODE -ne 0) { throw "Push bị từ chối; không dùng force: $branch" }
}
```
