"""Files people attach to a message (a reply, or the request that starts a run): images, PDFs, Office
documents and text files (CSV, TXT, JSON, ...).

They are saved in the run's workspace under docs/attachments/ (not sent through the workflow: the bytes
would exceed what a signal or an activity input may carry). The message names them after ATTACH_MARK,
each with the placeholder the text uses for it ("[image 1]", "[file 2: mapping.xlsx]"), so the agent
knows which file a sentence means, and the console can show them again (ui/static/app.js
splitAttachments), whichever channel the message came from. An Excel workbook also gets one CSV per
sheet next to it: the sandbox has no spreadsheet library, and agents read CSV directly.
"""

from __future__ import annotations

import csv
import io
import re
import secrets
import zipfile
from xml.etree import ElementTree

ATTACH_DIR = "docs/attachments"
ATTACH_MARK = "[myorch: attached files]"
OLD_MARK = "[myorch: attached images]"  # messages before files could be attached (images only, no placeholders)
MAX_ATTACH = 10
MAX_ATTACH_BYTES = 10_000_000  # one file
MAX_IMAGE_BYTES = 5_000_000  # what the model takes per image
IMAGE_EXTS = ("png", "jpg", "gif", "webp")
OFFICE_ZIP = ("xlsx", "docx", "pptx")
OFFICE_OLE = ("xls", "doc", "ppt")
TEXT_EXTS = ("csv", "tsv", "txt", "md", "json", "yaml", "yml", "xml", "log", "sql")
EXTS = IMAGE_EXTS + ("pdf",) + OFFICE_ZIP + OFFICE_OLE + TEXT_EXTS
ATTACH_PATH = re.compile(r"docs/attachments/[0-9a-f]{16}\.(?:" + "|".join(EXTS) + ")")
# The placeholder a message uses for an attachment; the console inserts it where the file was pasted.
LABEL = re.compile(r"\[(?:image|file) \d{1,2}(?:: [^\[\]\n]{1,120})?\]")
KINDS = "images, PDF, Word, Excel, PowerPoint and text files (CSV, TXT, Markdown, JSON, YAML, XML, logs, SQL)"


def sniff_image(data: bytes) -> str | None:
    """The extension of what the bytes are, by their signature (the name or type a browser sends is not trusted)."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def sniff_file(data: bytes, name: str = "") -> str:
    """The extension a file is saved with: by its signature, and for documents and text also by its name.
    ValueError for what may not be attached."""
    shown = name or "The file"
    if not data:
        raise ValueError(f"{shown} is empty.")
    if len(data) > MAX_ATTACH_BYTES:
        raise ValueError(f"{shown} is larger than {MAX_ATTACH_BYTES // 1_000_000} MB.")
    if img := sniff_image(data):
        if len(data) > MAX_IMAGE_BYTES:
            raise ValueError(f"{shown}: an image may be at most {MAX_IMAGE_BYTES // 1_000_000} MB.")
        return img
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if data.startswith(b"%PDF-"):
        return "pdf"
    if ext in OFFICE_ZIP and data.startswith(b"PK\x03\x04"):
        return ext
    if ext in OFFICE_OLE and data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return ext
    if ext in TEXT_EXTS or not ext:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = "\x00"
        if "\x00" not in text:
            return ext or "txt"
    raise ValueError(f"{shown} cannot be attached: only {KINDS}.")


def check_images(images: list[bytes]) -> list[str]:
    """The extension of each image, or ValueError (attachments sent as images only: older clients)."""
    if len(images) > MAX_ATTACH:
        raise ValueError(f"Attach at most {MAX_ATTACH} files.")
    exts = []
    for data in images:
        if sniff_image(data) is None:
            raise ValueError("Only PNG, JPEG, GIF and WebP images can be attached as images.")
        exts.append(sniff_file(data))
    return exts


def new_path(ext: str) -> str:
    return f"{ATTACH_DIR}/{secrets.token_hex(8)}.{ext}"


def label_for(n: int, path: str, name: str = "", label: str = "") -> str:
    """The placeholder for the n-th attachment: the one the message uses when it is well formed, else made here."""
    if label and LABEL.fullmatch(label):
        return label
    if path.rsplit(".", 1)[-1] in IMAGE_EXTS:
        return f"[image {n}]"
    clean = re.sub(r"[\[\]\n]", "", name).strip()[:120]
    return f"[file {n}: {clean}]" if clean else f"[file {n}]"


def xlsx_sheets(data: bytes, max_rows: int = 20000) -> list[tuple[str, str]]:
    """The sheets of an .xlsx workbook as (name, CSV text), with the standard library only: cell values
    as Excel stores them (numbers and dates as numbers, formulas as their last computed value)."""
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
          "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships"}
    rel_ns = "{http://schemas.openxmlformats.org/package/2006/relationships}"
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = set(z.namelist())
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            for si in ElementTree.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", ns):
                shared.append("".join(t.text or "" for t in si.iter(f"{{{ns['m']}}}t")))
        rels = {r.get("Id"): r.get("Target", "") for r in ElementTree.fromstring(z.read("xl/_rels/workbook.xml.rels")).iter(f"{rel_ns}Relationship")}
        out = []
        for sheet in ElementTree.fromstring(z.read("xl/workbook.xml")).iter(f"{{{ns['m']}}}sheet"):
            target = rels.get(sheet.get(f"{{{ns['r']}}}id"), "")
            path = target.lstrip("/") if target.startswith("/") else f"xl/{target}"
            if path not in names:
                continue
            rows: list[list[str]] = []
            for row in ElementTree.fromstring(z.read(path)).iter(f"{{{ns['m']}}}row"):
                cells: dict[int, str] = {}
                for c in row.findall("m:c", ns):
                    col = 0
                    for ch in re.match(r"[A-Z]*", c.get("r", "")).group(0):
                        col = col * 26 + ord(ch) - 64
                    col = (col or len(cells) + 1) - 1
                    kind, v = c.get("t"), c.find("m:v", ns)
                    if kind == "s" and v is not None and (v.text or "").isdigit() and int(v.text) < len(shared):
                        cells[col] = shared[int(v.text)]
                    elif kind == "inlineStr":
                        cells[col] = "".join(t.text or "" for t in c.iter(f"{{{ns['m']}}}t"))
                    elif kind == "b" and v is not None:
                        cells[col] = "TRUE" if v.text == "1" else "FALSE"
                    elif v is not None:
                        cells[col] = v.text or ""
                rows.append([cells.get(i, "") for i in range(max(cells) + 1)] if cells else [])
                if len(rows) >= max_rows:
                    break
            buf = io.StringIO()
            csv.writer(buf, lineterminator="\n").writerows(rows)
            out.append((sheet.get("name") or f"Sheet{len(out) + 1}", buf.getvalue()))
        return out


def derived_files(path: str, data: bytes) -> dict[str, bytes]:
    """Files made from an attachment for the agents: an .xlsx workbook's sheets as <name>-sheet<n>.csv.
    A workbook that cannot be read gets none (the agent still has the file)."""
    if not path.endswith(".xlsx"):
        return {}
    try:
        sheets = xlsx_sheets(data)
    except (zipfile.BadZipFile, KeyError, ElementTree.ParseError, ValueError):
        return {}
    stem = path[: -len(".xlsx")]
    return {f"{stem}-sheet{n}.csv": f"# sheet: {name}\n{text}".encode() for n, (name, text) in enumerate(sheets, 1)}


def attach_block(entries: list[dict]) -> str:
    """What the message carries about its attachments. Each entry: path, label (its placeholder in the
    text), and derived (paths made from it, e.g. CSV sheets). Plain path strings: images, labelled here."""
    lines = []
    for n, e in enumerate(entries, 1):
        e = {"path": e} if isinstance(e, str) else e
        label = label_for(n, e["path"], e.get("name", ""), e.get("label", ""))
        extra = e.get("derived") or []
        lines.append(f"- {label} /sandbox/workspace/{e['path']}"
                     + (f" (each sheet as CSV: {', '.join(f'/sandbox/workspace/{p}' for p in extra)})" if extra else ""))
    return (f"\n\n{ATTACH_MARK}\nThe user attached these files; the message refers to each by its placeholder in brackets. "
            "Open images with the Read tool; read the other files with the tools you have (spreadsheets also come as CSV):\n"
            + "\n".join(lines))
