"""Prompt & router hint cho feature đọc tệp cục bộ."""

CASE_FILES = (
    "Khi tìm tài liệu chưa rõ tên/đuôi: dùng `list_local_files` để kiểm tra ngày sửa đổi "
    "và đuôi tệp, chọn đúng `read_pdf_file` cho `.pdf` hoặc `read_document_file` cho "
    "`.docx`/`.txt`/`.md` (dùng `section='tail'` để lấy phần cuối/kết luận). Nếu gặp "
    "`unsupported_format`, tự chuyển sang công cụ gợi ý trong ngữ cảnh bổ sung."
)

ROUTER_HINT = "- files: quét thư mục và đọc tài liệu cục bộ (.pdf, .docx, .txt, .md)"
