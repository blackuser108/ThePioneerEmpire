"""General-purpose, instruction-driven domain checklists for Track 2 workflows.

Selects at most two concise domain checklists based purely on generic business
keywords in the task instruction. Contains zero task IDs, entity names, or
hardcoded answers, and returns an empty string for generic/short instructions.
"""
from __future__ import annotations

import re

_DOMAINS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "pricing_inventory",
        re.compile(
            r"giá bán|bảng giá|định giá|biên lợi nhuận|nhập kho|xuất kho|tồn kho|"
            r"kiểm kê|chốt sổ|cắt kỳ|phiếu chi|phiếu nhập|phiếu xuất|giao hàng|"
            r"đơn giao|vận chuyển|tồn cuối|đổi giá|điều chỉnh giá",
            re.I,
        ),
        "[Domain checklist — Pricing / Inventory / Vouchers] "
        "Compute all pricing formulas, VAT, margin/markup, and rounding rules in Python before acting; "
        "verify EVERY in-scope SKU. For inventory/cutoff tasks, roll back post-cutoff movements strictly in Python "
        "(ton_so = current_stock - post_cutoff_inbound + post_cutoff_outbound) by exact cutoff date and exclude cancelled/draft/unposted movements. "
        "Inspect current record states before creating/updating vouchers or orders so no qualifying item is skipped or duplicated.",
    ),
    (
        "spreadsheet_finance",
        re.compile(
            r"bảng lương|tính lương|thuế tncn|phụ cấp|giảm trừ|chấm công|sổ cái|"
            r"sổ quỹ|kế toán|hạch toán|đối soát|doanh thu|tách đơn|phê duyệt chi|"
            r"bảng điểm|điểm trung bình|xếp loại|học sinh|sinh viên|\.xlsx\b",
            re.I,
        ),
        "[Domain checklist — Spreadsheets / Finance / HR] "
        "Load ALL sheets, notes, and policy rules in one data_run Python call before computing. "
        "For payroll/tax/allowances, follow policy order strictly for gross, insurance caps, dependents, prorated days, and rounding. "
        "For ledgers, revenue, grades, or split orders, strip currency suffixes (' đ', ' VND') and thousand dots when parsing text numbers, "
        "evaluate every note carefully (exclude 'chi hộ' unless negated, 'tạm ứng chưa quyết toán'/'chờ hoàn ứng', and cancelled vouchers), "
        "join on exact keys + date windows, and verify exact sorting/tie-breaks. When editing an existing .xlsx, pass source=... with only modified cells.",
    ),
    (
        "logs_backup_config",
        re.compile(
            r"nhật ký|\blog\b|\.log\b|\.gz\b|múi giờ|\butc\b|sao lưu|backup|"
            r"khôi phục|phục hồi|restore|\.tar\b|archive|cấu hình|\bconfig\b|"
            r"\bpii\b|ẩn danh|che thông tin|phân quyền|/app/logs|/app/backup|/app/config|/app/chia_se",
            re.I,
        ),
        "[Domain checklist — Logs / Backups / Config / PII] "
        "Normalize EVERY timestamp format (UTC/Z, +00:00, +07:00, naive local, epoch) to the target timezone "
        "(typically UTC+7) BEFORE filtering time windows or correlating events across files. "
        "For backups, archive filenames are NOT chronological — ALWAYS parse dates (DD/MM/YYYY -> YYYY-MM-DD) and replay valid chains "
        "(full -> incremental <= target_date) in strict ascending date order (never letting an older full backup overwrite a newer chain), "
        "honoring deletions, checksums, and suspended/corrupt exclusions via tar_extract_batch. "
        "When exporting config/output directories, verify in Python that EVERY valid source file (including unchanged files) exists in /app/output/<dir>/ before qa_verify. "
        "Scan directories recursively with list_files()+read_file() in one Python call; apply dictionary date-overlap priority (latest start date, earliest end date) strictly.",
    ),
    (
        "documents_ocr",
        re.compile(
            r"hóa đơn|hoá đơn|chứng từ|biên lai|biên bản|hợp đồng|phụ lục|"
            r"viết tay|\bscan\b|ảnh chụp|dấu mộc|con dấu|gạch xóa|gạch bỏ|"
            r"\bocr\b|bảng kê|phiếu thu|bằng chữ",
            re.I,
        ),
        "[Domain checklist — Documents / OCR / Contracts] "
        "Cross-check numeric digits against written Vietnamese words ('bằng chữ'), line-item sums vs grand totals, "
        "and struck-through/amended values (keep valid replacement, ignore crossed-out values). "
        "Flag genuinely blurred or unreadable fields per policy instead of guessing. "
        "Batch multiple images in one doc_extract call (extra_paths) and check total PDF page count so trailing addenda or signature pages are never missed; "
        "later signed addenda supersede earlier clauses.",
    ),
    (
        "email_reconciliation",
        re.compile(
            r"mail\.local|email|thư điện tử|trả lời thư|gửi thư|phản hồi|"
            r"đính kèm|báo giá|nhà cung cấp|đấu thầu|hồ sơ dự thầu|bảo hành|"
            r"đối chiếu 3 chiều|đối chiếu ba bên|phiếu nhận hàng|erp\.local",
            re.I,
        ),
        "[Domain checklist — Email / Multi-Source Reconciliation] "
        "Before finishing, verify EVERY required deliverable: output file(s) with exact schema/sort order, "
        "ALL required ERP/Shop mutations, AND ALL required reply/notification emails (including quote-only/price-inquiry emails when required, without creating orders for quote-only or postponed requests). "
        "Read EVERY message in each email thread (later revisions override earlier ones) and ALL attachments "
        "(web_get for text/CSV/XML/JSON; web_download + doc_extract for PDF/images). "
        "Compute 3-way matches (PO/GRN/Invoice), per-warehouse quotes, tender disqualifications, and warranty eligibility in Python before deciding.",
    ),
    (
        "policy_refund_credit",
        re.compile(
            r"hoàn tiền|đổi trả|trả hàng|khuyến mãi|mã giảm giá|voucher|"
            r"hạn mức tín dụng|công nợ|quá hạn|công tác phí|tạm ứng|nghỉ phép|"
            r"phép năm|ngày làm việc|ngày lễ|reason_code|từ chối",
            re.I,
        ),
        "[Domain checklist — Policies / Refunds / Credit / Approvals] "
        "Distinguish calendar days vs business days (excluding Sat/Sun and listed public holidays), inclusive vs exclusive endpoints, and exact cutoff times. "
        "Compute refunds at SKU/line-item level from delivery date (unless policy states otherwise), excluding 0-VND free gifts from refundable value "
        "and applying proportional voucher/discount/shipping rules. "
        "Check promotion stacking/priority rules, process credit-limit running balances chronologically (unpaid debt + overdue/blacklist flags), "
        "and use exact required reason codes on rejection.",
    ),
)


def for_instruction(instruction: str, *, max_domains: int = 2) -> str:
    """Return concise domain workflow hints matching generic keywords in instruction."""
    if not isinstance(instruction, str) or len(instruction.strip()) < 20 or max_domains <= 0:
        return ""
    scored: list[tuple[int, int, str]] = []
    for idx, (_name, pattern, hint) in enumerate(_DOMAINS):
        hits = len({m.group(0).casefold() for m in pattern.finditer(instruction)})
        if hits > 0:
            scored.append((-hits, idx, hint))
    if not scored:
        return ""
    scored.sort()
    return "\n".join(hint for _, _, hint in scored[:max_domains])
