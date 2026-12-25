"""Recognize files and extract the text of common documents without Home Assistant."""

from contextlib import closing
from datetime import datetime, timedelta
from email import policy
from email.parser import BytesParser
from io import BytesIO
from pathlib import PurePosixPath
from posixpath import normpath
import quopri
import re
from types import SimpleNamespace
from unicodedata import category
from zipfile import ZipFile

from defusedxml.ElementTree import iterparse

from .mail_text import _extract, _html, imap_parts
from .planner import Problem

# Real documents rarely unpack to more. It also stops archive bombs.
_UNPACKED_LIMIT = 50 * 1024 * 1024
_COLUMN_LIMIT = 16384  # The widest Excel sheet.
_CLEAN_CHUNK = 65536
_IMAGES = {
    "image/jpeg": "image/jpeg", "image/png": "image/png", "image/webp": "image/webp", "image/gif": "image/gif",
}
_OPEN_XML = "application/vnd.openxmlformats-officedocument."
_ODF = "application/vnd.oasis.opendocument."
_MIME_KINDS = {
    **_IMAGES,
    "image/jpg": "image/jpeg",
    "application/pdf": "application/pdf",
    _OPEN_XML + "wordprocessingml.document": "docx",
    _OPEN_XML + "spreadsheetml.sheet": "xlsx",
    _OPEN_XML + "presentationml.presentation": "pptx",
    _OPEN_XML + "presentationml.slideshow": "pptx",
    _ODF + "text": "odt",
    _ODF + "spreadsheet": "ods",
    _ODF + "presentation": "odp",
    "application/json": "text",
    "application/ics": "ics",
    "application/xhtml+xml": "html",
    "message/rfc822": "eml",
    "text/calendar": "ics",
    "text/vcard": "vcf",
    "text/x-vcard": "vcf",
    "text/directory": "vcf",
    "text/html": "html",
    "text/plain": "text",
    "text/markdown": "text",
    "text/csv": "text",
    "text/comma-separated-values": "text",
    "text/tab-separated-values": "text",
}
_SUFFIX_KINDS = {
    "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp", "gif": "image/gif",
    "pdf": "application/pdf",
    "docx": "docx", "docm": "docx", "xlsx": "xlsx", "xlsm": "xlsx",
    "pptx": "pptx", "pptm": "pptx", "ppsx": "pptx",
    "odt": "odt", "ods": "ods", "odp": "odp",
    "txt": "text", "text": "text", "md": "text", "csv": "text", "tsv": "text", "log": "text", "json": "text",
    "ics": "ics", "ical": "ics", "vcf": "vcf", "vcard": "vcf", "eml": "eml", "htm": "html", "html": "html",
}
# Paragraph and character properties can hold tab stops. Fallback repeats a text box.
_SKIPPED = {
    "pPr", "rPr", "sectPr", "Fallback", "delText", "instrText", "rPh", "annotation", "tracked-changes",
}
_PARAGRAPHS = {"p", "h"}
_CELLS = {"tc", "table-cell", "covered-table-cell"}
_ROWS = {"tr", "table-row"}
_DATE_FORMATS = {*range(14, 23), *range(27, 37), *range(45, 48), *range(50, 59)}
_ENCRYPTED = {"multipart/encrypted", "application/pkcs7-mime", "application/x-pkcs7-mime"}
_BINARY_FIELDS = {"PHOTO", "LOGO", "SOUND", "KEY", "ATTACH"}


def file_kind(mime, name) -> str | None:
    """Trust a known file name first because clients often send a generic MIME type."""
    suffix = PurePosixPath(name).suffix[1:].lower() if isinstance(name, str) else ""
    if kind := _SUFFIX_KINDS.get(suffix):
        return kind
    return _MIME_KINDS.get(mime.partition(";")[0].strip().lower()) if isinstance(mime, str) else None


def is_attachment(kind) -> bool:
    """Tell whether the model reads the file itself."""
    return "/" in kind


def attachment_type(data) -> str | None:
    """Recognize the actual content, whatever the sender called it."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if b"%PDF-" in data[:1024]:
        return "application/pdf"
    return None


def _local(name):
    return name.rpartition("}")[2]


def _attribute(elem, name):
    return next((value for key, value in elem.attrib.items() if _local(key) == name), None)


class _Archive:
    """Count all unpacked bytes of one document while the parser reads them."""

    def __init__(self, archive):
        self._archive = archive
        self._left = _UNPACKED_LIMIT
        self.names = archive.namelist()

    def events(self, member, events=("end",)):
        with self._archive.open(member) as stream:

            def read(size=-1):
                data = stream.read(size if 0 <= size <= self._left else self._left + 1)
                self._left -= len(data)
                if self._left < 0:
                    raise Problem("unreadable")
                return data

            yield from iterparse(SimpleNamespace(read=read), events=events)


def _flat(elem, mixed):
    """Join visible text. OpenDocument keeps it in any element, Office only in t."""
    name = _local(elem.tag)
    if name in _SKIPPED:
        return ""
    if name == "tab":
        return "\t"
    if name in ("br", "cr", "line-break"):
        return "\n"
    if mixed and name == "s":
        count = _attribute(elem, "c") or "1"
        return " " * min(int(count), 100)
    parts = [elem.text or ""] if mixed or name == "t" else []
    for child in elem:
        parts.append(_flat(child, mixed))
        if _local(child.tag) in _PARAGRAPHS:
            parts.append("\n")
        if mixed:
            parts.append(child.tail or "")
    return "".join(parts)


def _repeat(elem):
    count = _attribute(elem, "number-columns-repeated")
    return min(int(count), _COLUMN_LIMIT) if count else 1


def _row(cells):
    """Yield cells one by one, so that repeated text stops at the output limit."""
    gap, found = 0, False
    for text, count in cells:
        if not text:
            gap += count
            continue
        for _ in range(count):
            yield "\t" * min(gap, _COLUMN_LIMIT)
            yield text
            gap, found = 1, True
    if found:
        yield "\n"


def _cell_text(elem, mixed):
    if _attribute(elem, "value-type") == "date" and (value := _attribute(elem, "date-value")):
        return value
    return " ".join(_flat(elem, mixed).split())


def _blocks(archive, member, *, mixed=False, sheets=False):
    """Yield paragraphs and tab-separated table rows in document order."""
    depth, row = 0, None
    for event, elem in archive.events(member, ("start", "end")):
        name = _local(elem.tag)
        unit = name in _PARAGRAPHS or name in _CELLS or name in _SKIPPED
        if event == "start":
            if not depth and name in _ROWS:
                row = []
            elif sheets and name == "table" and (title := _attribute(elem, "name")):
                yield f"[{title}]\n"
            depth += unit
            continue
        depth -= unit
        if depth:
            continue
        if name in _CELLS and row is not None:
            row.append((_cell_text(elem, mixed), _repeat(elem)))
        elif name in _ROWS:
            yield from _row(row or ())
            row = None
        elif name in _PARAGRAPHS and (text := _flat(elem, mixed).strip()):
            yield text + "\n"
        if unit or name in _ROWS:
            elem.clear()


def _related(archive, member):
    """Map relationship IDs of an Office part to archive members."""
    folder, _, name = member.rpartition("/")
    rows = {}
    for _, elem in archive.events(f"{folder}/_rels/{name}.rels"):
        if _local(elem.tag) == "Relationship" and elem.get("TargetMode") != "External":
            target = elem.get("Target", "")
            rows[elem.get("Id")] = target.lstrip("/") if target.startswith("/") else normpath(f"{folder}/{target}")
    return rows


def _docx(archive):
    # Office can number the main part, for example document2.xml.
    member = next(name for name in archive.names if re.fullmatch(r"word/document\d*\.xml", name))
    yield from _blocks(archive, member)


def _pptx(archive):
    member = "ppt/presentation.xml"
    targets = _related(archive, member)
    slides = [
        targets[_attribute_id(elem)] for _, elem in archive.events(member)
        if _local(elem.tag) == "sldId" and _attribute_id(elem) in targets
    ]
    for number, slide in enumerate(slides, 1):
        yield f"[{number}]\n"
        yield from _blocks(archive, slide)


def _attribute_id(elem):
    """Return r:id. A slide also has its own plain id attribute."""
    return next((value for key, value in elem.attrib.items() if key.endswith("}id")), None)


def _odf(kind, archive):
    yield from _blocks(archive, "content.xml", mixed=True, sheets=kind == "ods")


def _date_styles(archive):
    """Map cell styles that show a number as a date or time to whether they count elapsed time."""
    if "xl/styles.xml" not in archive.names:
        return {}
    custom, styles, index, inside = {}, {}, 0, False
    for event, elem in archive.events("xl/styles.xml", ("start", "end")):
        name = _local(elem.tag)
        if name == "cellXfs":
            inside = event == "start"
        elif event == "start":
            continue
        elif name == "numFmt":
            code = re.sub(r'"[^"]*"|\\.', "", elem.get("formatCode", ""))
            elapsed = bool(re.search(r"\[(?:h+|m+|s+)\]", code, re.IGNORECASE))
            code = re.sub(r"\[[^\]]*\]", "", code)
            if elapsed or re.search(r"[ymdhs]", code, re.IGNORECASE) and code.lower() != "general":
                custom[elem.get("numFmtId")] = elapsed
        elif name == "xf" and inside:
            style = elem.get("numFmtId", "0")
            if style in custom or int(style) in _DATE_FORMATS:
                styles[str(index)] = custom.get(style, style == "46")
            index += 1
    return styles


def _moment(value, epoch, elapsed):
    """Turn an Excel serial number into a date, a time, both or a duration."""
    number = float(value)
    if elapsed:
        minutes, seconds = divmod(round(abs(number) * 86400), 60)
        return f"{'-' if number < 0 else ''}{minutes // 60}:{minutes % 60:02d}:{seconds:02d}"
    moment = epoch + timedelta(seconds=round(number * 86400))
    if 0 <= number < 1:
        return f"{moment:%H:%M:%S}"
    return f"{moment:%Y-%m-%d}" if number.is_integer() else f"{moment:%Y-%m-%d %H:%M:%S}"


def _column(reference):
    column = 0
    for char in reference or "":
        if not "A" <= char <= "Z":
            break
        column = column * 26 + ord(char) - 64
    return column


def _cell(elem, strings, dates, epoch):
    kind = elem.get("t", "n")
    if kind == "inlineStr":
        return " ".join(_flat(elem, False).split())
    value = next((child.text or "" for child in elem if _local(child.tag) == "v"), "")
    if kind == "s" and value:
        return strings[int(value)]
    if kind == "n" and value and elem.get("s") in dates:
        try:
            return _moment(value, epoch, dates[elem.get("s")])
        except (ValueError, OverflowError):
            return value
    return " ".join(value.split())


def _xlsx(archive):
    member = "xl/workbook.xml"
    targets = _related(archive, member)
    sheets, epoch = [], datetime(1899, 12, 30)
    for _, elem in archive.events(member):
        name = _local(elem.tag)
        if name == "workbookPr" and elem.get("date1904") in ("1", "true"):
            epoch = datetime(1904, 1, 1)
        elif name == "sheet" and _attribute_id(elem) in targets:
            sheets.append((elem.get("name", ""), targets[_attribute_id(elem)]))
    strings = []
    if "xl/sharedStrings.xml" in archive.names:
        for _, elem in archive.events("xl/sharedStrings.xml"):
            if _local(elem.tag) == "si":
                strings.append(" ".join(_flat(elem, False).split()))
                elem.clear()
    dates = _date_styles(archive)
    for title, sheet in sheets:
        if "/worksheets/" not in sheet:
            continue
        yield f"[{title}]\n"
        for _, elem in archive.events(sheet):
            if _local(elem.tag) != "row":
                continue
            row, last = [], 0
            for cell in elem:
                column = _column(cell.get("r")) or last + 1
                row += [("", max(0, column - last - 1)), (_cell(cell, strings, dates, epoch), 1)]
                last = column
            yield from _row(row)
            elem.clear()


def _decode(data):
    """Read UTF-8, UTF-16 with its mark and the usual Windows encodings."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    if b"\0" in data:
        raise Problem("unreadable")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        # Cyrillic letters form words. Western accented letters stand apart.
        return data.decode("cp1251" if re.search(rb"[\xc0-\xff]{3}", data) else "cp1252", errors="replace")


def _lines(data):
    """Unfold calendar and contact lines, decode old vCards and drop embedded files."""
    text = _decode(re.sub(rb"\r?\n[ \t]", b"", data))
    skipping, lines, rows = False, [], iter(text.splitlines())
    for line in rows:
        head, colon, value = line.partition(":")
        if skipping and not re.fullmatch(r"[A-Za-z0-9.-]+(?:;.*)?", head if colon else ""):
            continue
        fields = head.upper().split(";")
        skipping = bool(colon) and fields[0].rpartition(".")[2] in _BINARY_FIELDS and (
            any("BASE64" in item or item in ("B", "ENCODING=B") for item in fields[1:]) or value.startswith("data:")
        )
        if skipping:
            continue
        if any("QUOTED-PRINTABLE" in item for item in fields[1:]):
            while value.endswith("="):
                value = value[:-1] + next(rows, "")
            charset = next((item[8:] for item in fields if item.startswith("CHARSET=")), "UTF-8")
            try:
                value = quopri.decodestring(value.encode()).decode(charset, errors="replace")
            except LookupError:
                pass
            line = f"{fields[0]}:{value}"
        lines.append(line)
    return "\n".join(lines)


def _eml(data):
    message = BytesParser(policy=policy.default).parsebytes(data)
    text = _extract(imap_parts(data, False))[0]
    # The letter itself or its only body can be encrypted. Encrypted attachments are just named.
    encrypted = message.get_content_type() in _ENCRYPTED or not text.strip() and any(
        part.get_content_type() in _ENCRYPTED and not part.get_filename() for part in message.walk()
    )
    if encrypted or not any(message[name] for name in ("From", "Subject", "Date")):
        raise Problem("unreadable")
    for name in ("From", "To", "Cc", "Date", "Subject"):
        if value := message[name]:
            yield f"{name}: {' '.join(str(value).split())}\n"
    for part in message.walk():
        if name := part.get_filename():
            yield f"Attachment: {' '.join(name.split())}\n"
    yield "\n" + text


_ARCHIVES = {"docx": _docx, "xlsx": _xlsx, "pptx": _pptx}


def _pieces(kind, data):
    if kind == "text":
        yield _decode(data)
    elif kind == "html":
        yield _html(_decode(data))
    elif kind in ("ics", "vcf"):
        yield _lines(data)
    elif kind == "eml":
        yield from _eml(data)
    else:
        with ZipFile(BytesIO(data)) as archive:
            unpacked = _Archive(archive)
            yield from _ARCHIVES[kind](unpacked) if kind in _ARCHIVES else _odf(kind, unpacked)


def extract_text(kind, data, limit) -> tuple[str, bool]:
    """Return the beginning of the text and whether something was left out."""
    parts, size = [], 0
    try:
        with closing(_pieces(kind, data)) as pieces:
            for piece in pieces:
                for start in range(0, len(piece), _CLEAN_CHUNK):
                    chunk = "".join(
                        char for char in piece[start:start + _CLEAN_CHUNK]
                        if char in "\n\t" or category(char)[0] != "C"
                    )
                    parts.append(chunk)
                    size += len(chunk)
                    if size > limit:
                        return "".join(parts)[:limit], True
    except Exception:
        # Parser errors can quote the file. A protected file fails here too.
        raise Problem("unreadable") from None
    return "".join(parts).strip(), False
