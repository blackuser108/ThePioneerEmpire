# ThePioneerEmpire

[Hướng dẫn nhận nhánh và gửi PR](CONTRIBUTING.md)

## VNPT AI · Track 2 — Phân công 4 người
**Bản tài liệu v2.1 · Giao tiếp v2.1 | 23–31/12/2026 | Mốc giờ Việt Nam**

Mục tiêu đầu tiên là chạy được một luồng từ đề bài đến kết quả trong container. Mỗi người nhận một thư mục riêng, một bộ dữ liệu giả và một tiêu chí nghiệm thu. Tên N1–N4 là vị trí để team điền tên khi nhận việc.

| Người | Nhánh | Phạm vi được sửa | Việc đầu tiên |
|---|---|---|---|
| N1 · Lead | feat/core | team_agent/agent.py, core/ trong team_agent, contracts.py, test_contract.py | Dùng dữ liệu giả nối đọc hóa đơn → ghi CSV |
| N2 · Dữ liệu | feat/data | team_agent/data/, tests/data/, Dockerfile, .dockerignore, requirements-dev.txt, requirements-check.txt | Đọc cấu trúc Excel, ghi và đọc lại CSV |
| N3 · Web và GUI | feat/ui | team_agent/ui/, tests/ui/ | Trả trạng thái màn hình và danh sách phần tử |
| N4 · Tài liệu | feat/doc | team_agent/doc/, tests/doc/ | Trích trường từ ảnh và báo khi không chắc |
| N4 · Đánh giá | feat/evaluation | team_agent/qa/, evaluation/, tests/qa/, tests/evaluation/ | Đối chiếu bằng chứng và đo token |

## Phạm vi v2.1

Luồng chung N1 Core Harness → N2 Data & Code / N3 Computer Use / N4 Vision → N4 Verification & QA → N1 Final Submission. Mỗi bài chỉ gọi nhánh cần thiết. N1 nhận phản hồi QA và điều chỉnh kế hoạch trong cùng lượt. Nộp bài là việc của đội sau cả batch.

Có sẵn bộ điều phối Core.call và Core.run, kiểm tra dữ liệu, so sánh QA, hàm đo ổn định, danh sách rà batch và demo. Chạy python demo.py để xem PASS, REPAIR rồi PASS và BLOCKED. Chỉ demo dùng công cụ giả. Các handle của data, ui và doc trả UNAVAILABLE. agent.py chưa kế thừa Harbor. Dockerfile chỉ thử bộ khung. Chưa có model, bộ thu thập bằng chứng hoặc tự nộp bài. Không dùng ZIP này nộp BTC.

## 1. Bắt đầu trong 30 phút

1. Chỉ chia sẻ thư mục này. Giữ key, bộ kit và thư mục job ngoài repo nhóm. Mỗi máy dùng bản kit gốc riêng.
2. Tại thư mục có README này, dùng Python 3.12 trong môi trường ảo và chạy các lệnh dưới đây. Test hợp đồng không cần Docker hay key.

```bash
python -m pip install -r requirements-dev.txt
python -m unittest -v
python demo.py
python -c "from test_contract import fixture; print(fixture('ui.act')[0].model_dump_json(indent=2))"
```

3. N1 tạo nhánh chính từ bộ khung. Mọi người tách nhánh từ cùng phiên bản. N2–N4 thay phần thân hàm mẫu `async def handle(req: Request, ctx: Context) -> Result` trong `__init__.py` của thư mục phụ trách. Mỗi người viết test riêng, tự giả lập hai hàm của Context bằng AsyncMock. N1 dùng fixture thay cho handler chưa có.
4. Gửi PR đầu tiên ngay khi chạy được một ca thành công và một ca lỗi. Ghi lệnh test, kết quả, giới hạn và phần cần người khác hỗ trợ. Gắn nhãn rõ dữ liệu giả hay chạy trên kit. Chỉ N1 sửa chuẩn sau khi báo cả nhóm và cập nhật fixture tương ứng.

## 2. Đầu vào, đầu ra và nghiệm thu

### N1 · Core và tích hợp

**Nhận** instruction, environment, context của Harbor, cấu hình model do BTC truyền và các hàm handle. **Trả** hành động tiếp theo, kết quả cuối trong container, trajectory từng bước và số liệu chạy đã bỏ thông tin nhạy cảm.

- Viết BaseAgent với setup/run, bộ đăng ký tool theo tiền tố data, ui, doc. Chuyển lệnh model thành Request hợp lệ, gọi đúng handler, chạy check rồi phản hồi kết quả về model.
- Cung cấp ctx.exec và ctx.infer. Chỉ Core giữ kết nối AsyncOpenAI, chọn model VNPT, ghi nội dung phản hồi cùng response ID vào trajectory.json trong logs_dir sau mỗi bước, kể cả lần gọi đọc ảnh. Mỗi task có trạng thái riêng.
- Áp timeout thực ở Core theo thời gian còn lại trong 600 giây. Chừa thời gian kiểm tra kết quả. Trước mắt dùng một vòng lặp đơn giản. Thử ý tưởng Harness² sau khi đo bản cơ sở.
- **Bàn giao** điểm vào dự kiến team_agent.agent:TeamAgent, hướng dẫn cài, lệnh chạy, bản ghi kết quả. Nghiệm thu khi gọi được cả ba module, không lẫn call_id giữa hai task và dừng đúng hạn khi tool treo. N1 phụ trách kiểm tra gói và nộp sau khi đội chốt.

### N2 · File, bảng tính và xử lý dữ liệu

**Nhận** đường dẫn file trong container, dữ liệu đã chuẩn hóa và chỉ dẫn phần được sửa. **Trả** mô tả cấu trúc, mẫu dữ liệu hoặc đường dẫn đầu ra đã đọc lại kiểm tra.

- Ưu tiên CSV, JSON và XLSX. Chạy Python trong container qua ctx.exec. Với XLSX, lưu bản kết quả từ source, giữ nguyên sheet và các ô ngoài phạm vi sửa. Sau đó mở rộng SQL, log, backup theo lỗi thực tế.
- Kiểm tra đường dẫn sau khi phân giải, chặn thoát thư mục qua .. hoặc symlink, kiểm tra kiểu ô và số cột. Không ghép trực tiếp chuỗi do model trả về vào lệnh shell.
- **Bàn giao** data.run, data.inspect, data.write, test file thiếu, CSV sai số cột và workbook nhiều sheet. Nghiệm thu bằng D2 tra nhiều mã và phần xuất file D4, sau đó phối hợp N4 làm D3 chuyển dữ liệu cũ. So sánh nội dung trước và sau, báo rõ ô bị thay đổi ngoài dự kiến.

### N3 · Web và giao diện

**Nhận** mục tiêu quan sát, hành động cụ thể, điều kiện trước và sau thao tác. **Trả** trạng thái hiện tại, phần tử có thể tương tác và bằng chứng thao tác đã có hiệu lực.

- Khảo sát công cụ sẵn có trong container. Dùng giao diện hoặc dịch vụ được đề cho phép. Tách thao tác chỉ đọc và thao tác thay đổi dữ liệu. Giữ phiên trong container, không trả cookie vào log.
- Kiểm tra đúng bản ghi và trạng thái trước khi bấm. Nếu mất phản hồi sau khi gửi, trả UNKNOWN_EFFECT rồi quan sát lại. Không tự gửi trùng. N1 giữ lịch sử operation_id theo task.
- **Bàn giao** ui.screenshot, ui.observe, ui.act và test màn hình thay đổi, nút biến mất, mất phản hồi. Nghiệm thu D1 tra cứu không phát sinh cập nhật, D5 không trả lời trùng, D6 không thay đổi đơn bị từ chối. N4 cung cấp nội dung chính sách, N1 quyết định hành động, N2 ghi file trả lời.

### N4 · PDF, ảnh và đánh giá

**Nhận** đường dẫn tài liệu, trường cần lấy, trang cần đọc. Khi đánh giá, nhận thêm số liệu đã lọc từ N1. **Trả** giá trị theo từng trường, trường chưa chắc, bằng chứng theo trang và bảng tổng hợp kết quả.

- Ưu tiên lấy text PDF, chỉ gửi trang ảnh cần thiết qua ctx.infer. Với hóa đơn, trả cả cột số lượng nếu cần tính tổng. Không đoán số mờ. N2 cộng số lượng, định dạng và kiểm tra file. N4 kiểm chứng độc lập sau khi N2 ghi.
- **Bàn giao** qa.verify, doc.extract, test PDF có text, ảnh mờ và trang thiếu. Nghiệm thu bằng D4 hóa đơn, D3 quy chế và D6 chính sách. Đối chiếu kết quả D4 sau khi N2 xuất file.
- Viết script đánh giá ngoài harness, đọc bản ghi được phép sau khi chạy. Mỗi dòng JSONL gồm run_id, task_id, revision, status, elapsed_ms, input_tokens, output_tokens, score, error_code. Thiếu số liệu để null. Chỉ điền score khi có kết quả chấm thực. N1 xuất số liệu, từng người tự phân tích lỗi module của mình.
- Báo cáo tỷ lệ đạt trên mẫu có chấm, số timeout, token/task và số task đạt cả 3 lần trên tập thử riêng. Không suy ra điểm public từ việc agent chạy xong. Tổng hợp báo cáo kỹ thuật cùng N1.

## 3. Chuẩn giao tiếp v2.1

Hai file dùng chung là [contracts.py](team_agent/contracts.py) và [test_contract.py](test_contract.py). Các module gọi hàm Python bất đồng bộ trong cùng tiến trình. JSON biểu diễn dữ liệu trao đổi, không cần dựng HTTP server. Core điều phối mọi lần gọi chéo.

| Lệnh | args ngoài tool | data khi thành công |
|---|---|---|
| data.run | engine (python, excel, sql, linux), task, inputs, params | result là object kết quả xử lý |
| ui.screenshot | target | path trong /tmp/ hoặc /app/, width và height tính bằng pixel |
| qa.verify | artifact, expected, observed, evidence, uncertain, mode, tolerance (numeric) | verdict, issues |
| doc.extract | path, fields, pages tùy chọn tính từ 1 | values chứa đủ tên trường, uncertain liệt kê tên chưa chắc |
| data.inspect | path | summary mô tả cấu trúc, sample tối đa 5 dòng đầu |
| data.write | path, content, source nếu sửa workbook | path trùng yêu cầu và verified=true sau khi đọc lại |
| ui.observe | target là current hoặc trang được phép | state là mô tả ngắn, elements là danh sách phần tử có id, role, text |
| ui.act | target là mã bản ghi ổn định kèm hành động, action, value, expected_before, expected_after, operation_id | state mới, operation_id gốc, verified=true khi quan sát thấy kết quả |

Quy ước content theo đuôi file, CSV dùng header và rows, JSON dùng chính giá trị cần ghi, XLSX dùng danh sách thay đổi như `{"cells":[{"sheet":"Sheet1","address":"C2","value":42}]}` kèm source. Phiên bản này ưu tiên file dưới /app/output/. Nếu đề cần vị trí khác, thống nhất mở rộng trước khi triển khai.

- ctx.exec(command, timeout_ms) trả (exit_code, stdout, stderr). ctx.infer(prompt, images, timeout_ms) trả chuỗi phản hồi, images là danh sách đường dẫn ảnh trong container. N1 xử lý việc truyền ảnh qua cơ chế Harbor cho phép.
- call_id là duy nhất cho từng lần gọi trong task. operation_id giữ nguyên cho cùng một thay đổi nghiệp vụ. timeout_ms tính theo mili giây, không vượt ngân sách còn lại. Core giới hạn tổng thời gian các bước con.
- success=true chỉ xác nhận tool đã làm xong phần việc. evidence chứa quan sát ngắn có thể kiểm tra lại. Trường chưa chắc để null và ghi tên trong uncertain. N1 phải giải quyết trước khi ghi kết quả phụ thuộc vào trường đó.
- Khi lỗi, trả success=false, data có thể rỗng, evidence là danh sách, error gồm code, message và retryable. INVALID_INPUT yêu cầu sửa tham số, AMBIGUOUS cần thêm dữ kiện, STATE_CHANGED cần đọc lại, UNAVAILABLE cần đổi công cụ. TIMEOUT, INTERNAL và VERIFY_FAILED cần xét tác động trước khi thử lại. UNKNOWN_EFFECT luôn retryable=false.
- check kiểm tra cấu trúc cơ bản và đối chiếu ID. Handler vẫn phải kiểm tra đường dẫn, nội dung, quyền thao tác và trạng thái thực. Dữ liệu giả chỉ nằm ở test.

### Tích hợp QA

N4 sở hữu team_agent/qa/ và evaluation/. N1 gọi Core.run(plan) với plan(core, issues) bất đồng bộ. Mỗi plan trả các trường cho qa.verify. expected là tiêu chí có căn cứ từ đề, observed do đọc lại độc lập. QA v2.1 mặc định dùng exact. PASS khi khớp có bằng chứng, REPAIR khi lệch, BLOCKED khi thiếu bằng chứng, trường quan sát hoặc còn nghi vấn. success của QA chỉ nói kiểm tra chạy được. Mặc định cho sửa một lần trong cùng lượt, không lặp thao tác ghi chưa rõ kết quả. Không coi PASS là điểm BTC.

N1 giữ kế hoạch, chọn model, bộ nhớ từng task, xử lý lỗi và ghi trajectory. N2 xử lý Python, Excel, SQL, Linux qua data.run. N3 phụ trách web, gui.local và Xvfb, dùng ui.screenshot trả đường dẫn ảnh cho N4 qua N1. N4 đọc ảnh, PDF, OCR, kiểm chứng và đo lường. Thử Harness² trên tập phát triển sau khi có bản cơ sở. Tách adapter Harbor và code gọi model khỏi demo.

### Ví dụ bàn giao D4 · đường dẫn thật, số liệu giả

N1 gửi N4

```json
{"version":"2.1","call_id":"c1","timeout_ms":30000,"args":{"tool":"doc.extract","path":"/app/files/hoa_don/HD_5953.png","fields":["tong_tien","ngay","so_luong"]}}
```

N4 trả N1

```json
{"version":"2.1","call_id":"c1","success":true,"data":{"values":{"tong_tien":42000,"ngay":"12/09/2026","so_luong":[1,2]},"uncertain":[]},"evidence":["Ảnh mẫu, cột SL có hai dòng 1 và 2"],"error":null}
```

N1 giao N2 cộng cột số lượng qua data.run rồi chuyển tổng cho data.write. Ví dụ rút gọn dưới đây chỉ minh họa phần ghi

```json
{"version":"2.1","call_id":"c3","timeout_ms":10000,"args":{"tool":"data.write","path":"/app/output/ket_qua.csv","content":{"header":["truong","gia_tri"],"rows":[["tong_tien",42000],["ngay","12/09/2026"],["tong_so_luong",3]]}}}
```

N2 trả N1

```json
{"version":"2.1","call_id":"c3","success":true,"data":{"path":"/app/output/ket_qua.csv","verified":true},"evidence":["Đọc lại UTF-8, đúng header, 3 dòng, khớp từng giá trị"],"error":null}
```

Ví dụ lỗi N3 trả N1 sau thao tác ghi

```json
{"version":"2.1","call_id":"c5","success":false,"data":{},"evidence":["Đã bấm lưu, chưa thấy trạng thái mới"],"error":{"code":"UNKNOWN_EFFECT","message":"Cần đọc lại bản ghi trước khi quyết định","retryable":false}}
```


## 4. Kiểm chứng và xử lý mất phản hồi

N2 phụ trách đọc lại tệp và kiểm kiểu dữ liệu, cột, công thức, dòng và giá trị. N3 đọc lại trạng thái đúng bản ghi. N4 quản lý QA chung, đối chiếu tài liệu và tổng hợp lỗi. N1 quyết định bước sửa. Các hàm so sánh đã có, phần thu thập bằng chứng thật vẫn cần viết.

| mode | Cách dùng |
|---|---|
| exact (mặc định) | Khớp toàn bộ khóa và giá trị, giữ kiểu. D4 truyền cả header và rows dạng danh sách theo thứ tự để phát hiện dòng thừa hoặc lặp. |
| subset | Chỉ kiểm các khóa cấp đầu yêu cầu, cho phép khóa khác. |
| schema | expected ánh xạ tên trường tới string, integer, number, boolean, array, object hoặc null. Kiểm đúng bộ khóa và kiểu cấp đầu. |
| numeric | Mọi giá trị là số, đúng bộ khóa. Truyền tolerance tuyệt đối không âm khi đề cho phép. |

Thiếu trường hoặc bằng chứng thì BLOCKED. Sai kiểu, thừa trường ngoài chế độ subset hoặc lệch giá trị thì REPAIR. Schema không xác nhận giá trị nghiệp vụ.

Sau UNKNOWN_EFFECT của ui.act, plan gọi ngay `await core.call(tool="ui.observe", target=target)` trước bước ghi tiếp theo. Dùng cùng target định danh duy nhất bản ghi và hành động. N3 phải đọc mới từ ứng dụng. Chỉ khi có bằng chứng và state khớp expected_after khác expected_before thì Core mở khóa. Giữ nguyên operation_id đã dùng, không bấm lại. Nếu plan kết thúc khi còn chờ, Core thử quan sát trước QA. Khi chưa rõ hoặc mất phản hồi data.write/data.run, giữ khóa và dừng an toàn. Không tự chạy lại thao tác ghi.

## 5. Docker và ngân sách

Dockerfile dùng requirements-check.txt với phiên bản và mã giấy phép từ môi trường test Python 3.12. N2 chạy tại thư mục chứa Dockerfile trên máy sạch, lưu kết quả build, phiên bản và giấy phép thư viện. Image này chỉ chạy test khung, chưa phải gói Private.

```bash
docker build --no-cache -t track2-check:2.1 .
docker run --rm --network none track2-check:2.1
docker run --rm --network none track2-check:2.1 python demo.py
docker run --rm --network none track2-check:2.1 python -m pip inspect
```

N2 chốt phiên bản thư viện, kiểm license, thử lại trên máy thứ hai và phối hợp N1 thay điểm vào theo hướng dẫn Private khi có TeamAgent. Không đưa key, job hoặc kit vào image.

Ngân sách đề xuất (triệu token) gồm N1 20, N2 10, N3 20, N4 15, batch chung 65, dự phòng 20. N1 duyệt sử dụng dự phòng. Mỗi lần gọi chỉ tính vào một nhóm. N4 dùng `evaluation.budget.balances(rows)` ngoài harness, mỗi dòng là (response_id, pool, total_tokens), pool thuộc N1, N2, N3, N4, batch, reserve. Số dư âm báo vượt dự toán. Thiếu usage thì ghi nhận riêng và đối soát trước khi chạy tiếp. Hàm chỉ tổng hợp log, không chặn gateway.

## 6. Lịch ghép code và điều kiện chốt

| Ngày | Đầu ra |
|---|---|
| 23/12 | Chốt giao tiếp 2.1, môi trường, nhánh và test. |
| 24/12 | N1 nối Harbor, API thật và trajectory. N2 + N4 ghép D4. N3 kiểm tra web. |
| 25/12 | Chạy 6 ví dụ. N3 dẫn D1 và D6, N2 dẫn D2 và D3, N4 dẫn D4, N1 dẫn D5. Thử riêng gui.local và Xvfb. |
| 26/12 | N1 chạy batch đầu đủ 100 bài sau khi kiểm tra môi trường. |
| 27/12 | N4 phân nhóm lỗi. Mỗi người sửa và đo lại bản cơ sở. |
| 28/12 | N2 dựng Docker sạch. N1 thử Harness² trên tập phát triển. |
| 29/12 | Chạy 3 lần trên cùng tập mẫu, so điểm, thời gian và token. Kiểm tra máy thứ hai. |
| 30/12 | Chốt Public, source và báo cáo tối đa 5 trang. N1 xác nhận kênh gửi với BTC, bảo đảm đủ tài liệu trong 24 giờ sau vòng 1. |
| 31/12 | N1 rà Docker, mã, license và tài liệu rồi nộp Private theo hướng dẫn BTC. |

**Quy tắc chung.** Dùng Python 3.12, Harbor 0.27.0 theo kit. Harness chỉ gọi model VNPT qua gateway BTC. Không lưu key vào repo, không đọc dữ liệu máy host, không sửa kit, task, job hay ZIP, không cài sẵn lời giải. Chỉ dùng bộ chấm ví dụ qua quy trình chính thức. Mỗi batch chính thức có đúng một lượt cho mỗi task, bị gián đoạn dùng batch resume. Không nhét báo cáo vào ZIP đã pack.

**Nguồn đối chiếu** gồm README.md, pyproject.toml và tasks/examples/ trong kit public-100, PDF tích hợp API v1.0 và [thể lệ Track 2](https://vnptai.io/sovereign-intelligence-now). Tên module, chuẩn v2.1 và mốc ghép code là đề xuất nội bộ. Bộ khung này chưa bao gồm agent chạy thật.
