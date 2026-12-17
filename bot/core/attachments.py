"""Parse bounded local attachments in a separate, time-limited interpreter."""
import csv
from itertools import islice
import os
from pathlib import Path
import subprocess
import sys
import zipfile


def parse_file_content(file_path, max_chars=35000):
    from .paths import received_dir
    try:
        raw = Path(file_path)
        path = raw.resolve(strict=True)
        if raw.is_symlink() or not path.is_file() or received_dir() not in path.parents:
            return "[错误: 非微信接收目录]"
        if path.stat().st_size > 60 * 1024 * 1024:
            return "[错误: 文件超过 60 MB]"
        limit = max(1, min(int(max_chars), 35000))
        env = {k: v for k, v in os.environ.items() if k in (
            "SystemRoot", "SYSTEMROOT", "PATH", "LANG", "HOME", "TEMP", "TMP", "USERPROFILE", "VIRTUAL_ENV")}
        proc = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), str(path), str(limit)],
                              capture_output=True, env=env, timeout=25, stdin=subprocess.DEVNULL)
        if proc.returncode:
            return "[错误: 文件损坏、格式不支持或超过资源限制]"
        return proc.stdout.decode("utf8")[:limit]
    except subprocess.TimeoutExpired:
        return "[错误: 解析超过 25 秒]"
    except (OSError, ValueError, TypeError):
        return "[错误: 无法读取文件]"


def _table(rows):
    for row in islice(rows, 101):
        yield " | ".join(str(c if c is not None else "")[:512].replace("\n", " ") for c in row[:100])


def _lines(p, limit):
    ext = p.suffix.lower()
    if ext in (".xlsx", ".docx"):
        with zipfile.ZipFile(p) as z:
            if len(z.infolist()) > 3000 or sum(i.file_size for i in z.infolist()) > 80 * 1024**2:
                raise ValueError("Expanded document too large")
    if ext == ".xlsx":
        import openpyxl
        book = openpyxl.load_workbook(p, read_only=True, data_only=True, keep_links=False)
        try:
            for sheet in book.worksheets[:5]:
                yield sheet.title
                yield from _table(sheet.iter_rows(max_row=min(sheet.max_row or 101, 101),
                                                 max_col=min(sheet.max_column or 100, 100), values_only=True))
        finally:
            book.close()
    elif ext == ".xls":
        import xlrd
        book = xlrd.open_workbook(str(p), on_demand=True)
        try:
            for i in range(min(book.nsheets, 5)):
                sheet = book.sheet_by_index(i)
                yield sheet.name
                yield from _table(sheet.row_values(j, 0, min(100, sheet.ncols)) for j in range(min(sheet.nrows, 101)))
        finally:
            book.release_resources()
    elif ext == ".pdf":
        from pypdf import PdfReader
        for index, page in enumerate(islice(PdfReader(p).pages, 50), 1):
            text = (page.extract_text() or "").strip()
            if text:
                yield f"第 {index} 页\n{text[:limit]}"
    elif ext == ".docx":
        from docx import Document
        doc = Document(p)
        for para in doc.paragraphs[:2000]:
            yield para.text[:limit]
        for table in doc.tables[:5]:
            yield from _table([cell.text for cell in row.cells[:100]] for row in islice(table.rows, 101))
    elif ext in (".doc", ".ppt", ".zip", ".env", ".exe", ".bin", ".png", ".jpg"):
        raise ValueError("Unsupported")
    else:
        with p.open("rb") as f:
            sample = f.read(4096)
        if b"\x00" in sample:
            raise ValueError("Binary")
        try:
            sample.decode("utf-8-sig")
            enc = "utf-8-sig"
        except UnicodeError:
            enc = "gb18030"
        with p.open(encoding=enc, errors="replace", newline="") as f:
            if ext == ".csv":
                csv.field_size_limit(65536)
                yield from _table(csv.reader(f))
            else:
                yield f.read(limit)


if __name__ == "__main__":
    if sys.platform.startswith("linux"):
        import resource
        resource.setrlimit(resource.RLIMIT_CPU, (20, 20))
        resource.setrlimit(resource.RLIMIT_AS, (1536 * 1024**2,) * 2)
        os.environ["OPENBLAS_NUM_THREADS"] = "1"
    src, size = Path(sys.argv[1]), int(sys.argv[2])
    for line in _lines(src, size):
        chunk = (line + "\n")[:size]
        sys.stdout.buffer.write(chunk.encode("utf8", errors="replace"))
        size -= len(chunk)
        if size <= 0:
            break
