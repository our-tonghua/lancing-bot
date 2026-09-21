"""Reading a resume file for the profile import.

PDFs go to Claude as they are (it reads their layout, and scanned pages too). Word files (.docx) and text files
are turned into plain text here, with their links, since Claude doesn't take Word files directly."""
import base64
import io
import re
import zipfile
import xml.etree.ElementTree as ET

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
URL = re.compile(r"https?://[^\s<>\"'()\[\]{}|\\^`]+[^\s<>\"'()\[\]{}|\\^`.,;:!?]")
TYPES = {".pdf": "pdf", ".docx": "docx", ".txt": "text", ".md": "text"}
MAX_BYTES = 10_000_000


class ResumeError(ValueError):
    """The file can't be used: the message says why, in plain words."""


def read(name, data):
    """What Claude gets from the file: {"kind": "pdf", "pdf_b64"} or {"kind": "text", "text", "links"}."""
    ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
    kind = TYPES.get(ext)
    if not kind:
        raise ResumeError("Use a PDF, a Word file (.docx) or a text file. For an older .doc file, save it as .docx "
                          "or PDF first.")
    if not data:
        raise ResumeError(f"{name} is empty.")
    if len(data) > MAX_BYTES:
        raise ResumeError(f"{name} is too big (10 MB at most).")
    if kind == "pdf":
        if not data.startswith(b"%PDF-"):
            raise ResumeError(f"{name} isn't a valid PDF.")
        return {"kind": "pdf", "pdf_b64": base64.standard_b64encode(data).decode("ascii")}
    if kind == "docx":
        text, links = docx_text(data, name)
    else:
        text, links = _decode(data), []
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) < 80:
        raise ResumeError(f"{name} has almost no text in it.")
    links = list(dict.fromkeys(links + URL.findall(text)))[:80]
    return {"kind": "text", "text": text[:60000], "links": links}


def _decode(data):
    for enc in ("utf-8-sig", "utf-16"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def _safe_xml(raw, name):
    # Word files never need these; refusing them rules out entity tricks in a crafted file. Word writes UTF-8, so a
    # file in UTF-16 or UTF-32 (where that check couldn't see them) is refused too.
    if b"<!DOCTYPE" in raw or b"<!ENTITY" in raw or b"\x00" in raw[:400] or raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        raise ResumeError(f"{name} has content BidPilot doesn't read. Save it as PDF and try that.")
    try:
        return ET.fromstring(raw)
    except ET.ParseError:
        raise ResumeError(f"{name} looks damaged. Save it again as .docx or PDF and try that.")


def docx_text(data, name="the file"):
    """The text of a Word file, in reading order: paragraphs, bullet points, table rows, and each link's address."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ResumeError(f"{name} isn't a valid Word file (.docx).")
    with z:
        try:
            info = z.getinfo("word/document.xml")
        except KeyError:
            raise ResumeError(f"{name} isn't a valid Word file (.docx).")
        if info.file_size > 20_000_000:
            raise ResumeError(f"{name} is too big to read.")
        root = _safe_xml(z.read(info), name)
        rels = {}
        try:
            rinfo = z.getinfo("word/_rels/document.xml.rels")
            if rinfo.file_size < 2_000_000:
                for rel in _safe_xml(z.read(rinfo), name):
                    if rel.get("TargetMode") == "External":
                        rels[rel.get("Id")] = rel.get("Target") or ""
        except KeyError:
            pass
    lines, links = [], []

    def runs(el, out):
        for ch in el:
            if ch.tag == f"{W}t":
                out.append(ch.text or "")
            elif ch.tag == f"{W}tab":
                out.append("\t")
            elif ch.tag in (f"{W}br", f"{W}cr"):
                out.append("\n")
            elif ch.tag == f"{W}hyperlink":
                start = len(out)
                runs(ch, out)
                target = rels.get(ch.get(f"{R}id"), "")
                if target.startswith(("http://", "https://")):
                    links.append(target)
                    if target not in "".join(out[start:]):
                        out.append(f" ({target})")
            elif ch.tag not in (f"{W}pPr", f"{W}rPr", f"{W}instrText"):
                runs(ch, out)

    def paragraph(p):
        out = []
        runs(p, out)
        text = "".join(out).strip()
        if text:
            bullet = p.find(f"{W}pPr/{W}numPr") is not None
            lines.append(("- " if bullet else "") + text)

    def block(el):
        for ch in el:
            if ch.tag == f"{W}p":
                paragraph(ch)
            elif ch.tag == f"{W}tbl":
                for tr in ch.iter(f"{W}tr"):
                    cells = []
                    for tc in tr.findall(f"{W}tc"):
                        out = []
                        for p in tc.iter(f"{W}p"):
                            runs(p, out)
                            out.append(" ")
                        cells.append(re.sub(r"\s+", " ", "".join(out)).strip())
                    if any(cells):
                        lines.append(" | ".join(cells))
            elif ch.tag != f"{W}sectPr":
                block(ch)

    body = root.find(f"{W}body")
    if body is None:
        raise ResumeError(f"{name} isn't a valid Word file (.docx).")
    block(body)
    return "\n".join(lines), links

