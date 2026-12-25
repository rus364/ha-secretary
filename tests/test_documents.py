"""Extract text from synthetic documents."""

from email.message import EmailMessage
from io import BytesIO
import tracemalloc
import unittest
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

from custom_components.secretary import documents
from custom_components.secretary.documents import attachment_type, extract_text, file_kind
from custom_components.secretary.planner import Problem

RELS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def packed(**parts):
    data = BytesIO()
    with ZipFile(data, "w", ZIP_DEFLATED) as archive:
        for name, text in parts.items():
            archive.writestr(name, text)
    return data.getvalue()


def relationships(*targets):
    rows = "".join(f'<Relationship Id="r{i}" Target="{target}"/>' for i, target in enumerate(targets, 1))
    return f"<Relationships>{rows}</Relationships>"


def docx(body, member="word/document.xml"):
    return packed(**{member: (
        f'<w:document xmlns:w="w" xmlns:mc="mc" xmlns:wp="wp"><w:body>{body}</w:body></w:document>'
    )})


def xlsx(rows, *, shared="", formats="", styles="", workbook=""):
    return packed(**{
        "xl/workbook.xml": (
            f'<workbook xmlns:r="{RELS}">{workbook}<sheets><sheet name="Plan" sheetId="7" r:id="r1"/></sheets></workbook>'
        ),
        "xl/_rels/workbook.xml.rels": relationships("worksheets/sheet1.xml"),
        "xl/sharedStrings.xml": f"<sst>{shared}</sst>",
        "xl/styles.xml": (
            f"<styleSheet><numFmts>{formats}</numFmts><cellStyleXfs><xf numFmtId='14'/></cellStyleXfs>"
            f"<cellXfs>{styles}</cellXfs></styleSheet>"
        ),
        "xl/worksheets/sheet1.xml": f"<worksheet><sheetData>{rows}</sheetData></worksheet>",
    })


class DocumentText(unittest.TestCase):
    def text(self, kind, data, limit=1000):
        text, cut = extract_text(kind, data, limit)
        self.assertFalse(cut)
        return text

    def unreadable(self, kind, data):
        with self.assertRaisesRegex(Problem, "^unreadable$") as caught:
            extract_text(kind, data, 1000)
        self.assertTrue(caught.exception.__suppress_context__)

    def test_kind_prefers_the_file_name_and_lists_only_readable_types(self):
        for mime, name, kind in (
            ("application/octet-stream", "Plan.DOCX", "docx"),
            ("application/pdf", "", "application/pdf"),
            ("image/jpeg", "scan", "image/jpeg"),
            ("text/plain; charset=utf-8", None, "text"),
            ("text/x-vcard", "card.vcf", "vcf"),
            ("application/vnd.oasis.opendocument.spreadsheet", "", "ods"),
            ("application/msword", "old.doc", None),
            ("image/heic", "photo.heic", None),
            ("video/mp4", "clip.mp4", None),
            ("application/zip", "files.zip", None),
            (None, None, None),
        ):
            with self.subTest(mime=mime, name=name):
                self.assertEqual(file_kind(mime, name), kind)

    def test_attachment_type_comes_from_the_content(self):
        for data, kind in (
            (b"\xff\xd8\xff\xe0", "image/jpeg"), (b"\x89PNG\r\n\x1a\n", "image/png"), (b"GIF89a", "image/gif"),
            (b"RIFF0000WEBPVP8", "image/webp"), (b"\n%PDF-1.7", "application/pdf"), (b"<svg/>", None), (b"", None),
        ):
            self.assertEqual(attachment_type(data), kind)

    def test_word_keeps_paragraphs_tables_and_text_boxes_once(self):
        body = (
            "<w:p><w:pPr><w:tabs><w:tab/></w:tabs></w:pPr><w:r><w:t>Team</w:t><w:tab/><w:t> meeting</w:t></w:r>"
            "<w:del><w:r><w:delText>old</w:delText></w:r></w:del></w:p>"
            "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>When</w:t></w:r></w:p></w:tc>"
            "<w:tc><w:p><w:r><w:t>12</w:t></w:r></w:p><w:p><w:r><w:t>May</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
            "<w:p><w:r><mc:AlternateContent><mc:Choice><wp:posOffset>99</wp:posOffset>"
            "<w:txbxContent><w:p><w:r><w:t>Box</w:t></w:r></w:p></w:txbxContent></mc:Choice>"
            "<mc:Fallback><w:p><w:r><w:t>Box</w:t></w:r></w:p></mc:Fallback></mc:AlternateContent></w:r></w:p>"
        )
        expected = "Team\t meeting\nWhen\t12 May\nBox"
        self.assertEqual(self.text("docx", docx(body)), expected)
        self.assertEqual(self.text("docx", docx(body, "word/document2.xml")), expected)

    def test_excel_keeps_columns_and_shows_dates(self):
        rows = (
            '<row><c r="A1" t="s"><v>0</v></c><c r="C1" t="inlineStr"><is><t>Room</t></is></c></row><row/>'
            '<row><c r="A2" s="1"><v>46387</v></c><c r="B2" s="2"><v>0.75</v></c><c r="C2" s="2"><v>46387.5</v></c>'
            '<c r="D2"><v>46387</v></c><c r="E2" t="str"><f>1+1</f><v>two</v></c><c r="F2" s="3"><v>5</v></c></row>'
        )
        data = xlsx(
            rows, shared="<si><r><t>Next </t></r><r><t>date</t></r><rPh><t>x</t></rPh></si>",
            formats='<numFmt numFmtId="164" formatCode="hh:mm"/><numFmt numFmtId="165" formatCode="0&quot;days&quot;"/>',
            styles='<xf numFmtId="0"/><xf numFmtId="14"/><xf numFmtId="164"/><xf numFmtId="165"/>',
        )
        self.assertEqual(
            self.text("xlsx", data),
            "[Plan]\nNext date\t\tRoom\n2026-12-31\t18:00:00\t2026-12-31 12:00:00\t46387\ttwo\t5",
        )
        old = xlsx('<row><c s="0"><v>0</v></c><c s="0"><v>1</v></c></row>', styles='<xf numFmtId="14"/>',
                   workbook='<workbookPr date1904="1"/>')
        self.assertEqual(self.text("xlsx", old), "[Plan]\n00:00:00\t1904-01-02")

    def test_excel_keeps_durations_and_wide_rows(self):
        rows = (
            '<row><c r="A1" s="0"><v>1.5</v></c><c r="B1" s="1"><v>0.0625</v></c><c r="C1" s="0"><v>-0.5</v></c>'
            '<c r="IW1"><v>257</v></c></row>'
        )
        data = xlsx(
            rows, formats='<numFmt numFmtId="164" formatCode="[h]:mm"/>',
            styles='<xf numFmtId="164"/><xf numFmtId="46"/>',
        )
        self.assertEqual(self.text("xlsx", data), "[Plan]\n36:00:00\t1:30:00\t-12:00:00" + "\t" * 254 + "257")

    def test_repeated_cells_stop_at_the_output_limit(self):
        word = "x" * 1000
        sheet = (
            '<d xmlns:table="b" xmlns:text="t"><table:table-row><table:table-cell '
            f'table:number-columns-repeated="1000000000"><text:p>{word}</text:p></table:table-cell></table:table-row></d>'
        )
        shared = xlsx("<row>" + '<c t="s"><v>0</v></c>' * 5000 + "</row>", shared=f"<si><t>{word}</t></si>")
        far = xlsx(f'<row><c r="{"Z" * 40}1"><v>1</v></c></row>')
        for kind, data in (("ods", packed(**{"content.xml": sheet})), ("xlsx", shared), ("xlsx", far)):
            tracemalloc.start()
            text, cut = extract_text(kind, data, 3000)
            peak = tracemalloc.get_traced_memory()[1]
            tracemalloc.stop()
            self.assertEqual((len(text), cut), (3000, True))
            self.assertLess(peak, 5_000_000)

    def test_powerpoint_follows_the_presentation_order(self):
        slide = '<p:sld xmlns:p="p" xmlns:a="a"><a:p><a:r><a:t>{}</a:t></a:r><a:br/><a:r><a:t>end</a:t></a:r></a:p></p:sld>'
        data = packed(**{
            "ppt/presentation.xml": (
                f'<p:presentation xmlns:p="p" xmlns:r="{RELS}"><p:sldIdLst><p:sldId id="256" r:id="r2"/>'
                '<p:sldId id="257" r:id="r1"/></p:sldIdLst></p:presentation>'
            ),
            "ppt/_rels/presentation.xml.rels": relationships("../ppt/slides/slide1.xml", "/ppt/slides/slide2.xml"),
            "ppt/slides/slide1.xml": slide.format("One"), "ppt/slides/slide2.xml": slide.format("Two"),
        })
        self.assertEqual(self.text("pptx", data), "[1]\nTwo\nend\n[2]\nOne\nend")

    def test_open_document_text_sheet_and_slides(self):
        content = (
            '<office:document-content xmlns:office="o" xmlns:text="t" xmlns:table="b">{}</office:document-content>'
        )
        text = (
            "<text:tracked-changes><text:p>removed</text:p></text:tracked-changes>"
            '<text:h>Trip</text:h><text:p>Train<text:s text:c="2"/><text:span>at</text:span> nine<text:tab/>sharp'
            "<office:annotation><text:p>private note</text:p></office:annotation></text:p>"
        )
        for kind in ("odt", "odp"):
            self.assertEqual(self.text(kind, packed(**{"content.xml": content.format(text)})), "Trip\nTrain  at nine\tsharp")
        table = (
            '<table:table table:name="May"><table:table-row><table:table-cell><text:p>Day</text:p></table:table-cell>'
            '<table:table-cell table:number-columns-repeated="2"/>'
            '<table:table-cell office:value-type="date" office:date-value="2026-05-12"><text:p>12.05</text:p>'
            '</table:table-cell><table:table-cell table:number-columns-repeated="16000"/></table:table-row>'
            '<table:table-row table:number-rows-repeated="1000000"><table:table-cell/></table:table-row></table:table>'
        )
        self.assertEqual(self.text("ods", packed(**{"content.xml": content.format(table)})), "[May]\nDay\t\t\t2026-05-12")

    def test_plain_text_encodings(self):
        for data in (
            "Привет, мир".encode(), "Привет, мир".encode("utf-8-sig"), "Привет, мир".encode("utf-16"),
            "Привет, мир".encode("cp1251"),
        ):
            self.assertEqual(self.text("text", data), "Привет, мир")
        self.assertEqual(self.text("text", "Café à Paris".encode("cp1252")), "Café à Paris")
        self.assertEqual(self.text("text", b"a,b\r\n1,2\x07\r\n"), "a,b\n1,2")
        self.unreadable("text", b"\x00\x01\x02")

    def test_calendar_and_contact_files_drop_embedded_data(self):
        card = (
            "BEGIN:VCARD\r\nVERSION:2.1\r\nFN;CHARSET=UTF-8;ENCODING=QUOTED-PRINTABLE:=D0=9F=D0=\r\n=B0=D1=82\r\n"
            "PHOTO;ENCODING=BASE64;JPEG:/9j/4AAQ\r\n SkZJRg\r\nabcd==\r\n\r\nitem1.EMAIL:pat@example.invalid\r\nEND:VCARD\r\n"
        )
        self.assertEqual(
            self.text("vcf", card.encode()),
            "BEGIN:VCARD\nVERSION:2.1\nFN:Пат\nitem1.EMAIL:pat@example.invalid\nEND:VCARD",
        )
        event = (
            "BEGIN:VEVENT\r\nSUMMARY:Long na\r\n me\r\nATTACH;ENCODING=BASE64;VALUE=BINARY:AAAA\r\n"
            "ATTACH:https://example.invalid/a\r\nDTSTART:20261231T100000Z\r\nEND:VEVENT\r\n"
        )
        self.assertEqual(
            self.text("ics", event.encode()),
            "BEGIN:VEVENT\nSUMMARY:Long name\nATTACH:https://example.invalid/a\nDTSTART:20261231T100000Z\nEND:VEVENT",
        )

    def test_saved_mail_and_web_page(self):
        message = EmailMessage()
        message["From"] = "Пат <pat@example.invalid>"
        message["Subject"] = "Встреча"
        message.set_content("Plain body")
        message.add_alternative("<p>HTML body</p>", subtype="html")
        message.add_attachment(b"1", maintype="application", subtype="pdf", filename="plan.pdf")
        text = self.text("eml", bytes(message))
        self.assertEqual(
            text, "From: Пат <pat@example.invalid>\nSubject: Встреча\nAttachment: plan.pdf\n\nPlain body",
        )
        self.unreadable("eml", b"no headers here")
        for kind in ('multipart/encrypted; boundary="b"', "application/pkcs7-mime; smime-type=enveloped-data"):
            self.unreadable("eml", f"From: a@example.invalid\nSubject: Plan\nContent-Type: {kind}\n\nsecret".encode())
        message = EmailMessage()
        message["Subject"] = "Plan"
        message.set_content("Readable body")
        message.add_attachment(b"1", maintype="application", subtype="pkcs7-mime", filename="old.p7m")
        self.assertEqual(self.text("eml", bytes(message)), "Subject: Plan\nAttachment: old.p7m\n\nReadable body")
        message = EmailMessage()
        message["Subject"] = "Plan"
        message.add_attachment(b"1", maintype="application", subtype="pkcs7-mime", filename="old.p7m")
        self.assertEqual(self.text("eml", bytes(message)), "Subject: Plan\nAttachment: old.p7m")
        self.unreadable("eml", (
            b'Subject: Plan\nContent-Type: multipart/mixed; boundary="a"\n\n--a\n'
            b'Content-Type: multipart/encrypted; boundary="b"\n\n--b\n'
            b"Content-Type: application/pgp-encrypted\n\nVersion: 1\n--b--\n--a\n"
            b'Content-Type: application/pdf; name="plan.pdf"\n\n1\n--a--\n'
        ))
        self.assertEqual(self.text("html", b"<title>x</title><script>1</script><p>One</p><p>Two</p>"), "x\nOne\nTwo")

    def test_long_text_is_cut_without_reading_the_rest(self):
        paragraph = "<w:p><w:r><w:t>word</w:t></w:r></w:p>"
        text, cut = extract_text("docx", docx(paragraph * 50000 + "<broken"), 12)
        self.assertEqual((text, cut), ("word\nword\nwo", True))
        self.assertEqual(extract_text("text", b"x" * 12, 12), ("x" * 12, False))

    def test_damaged_protected_and_oversized_files_are_unreadable(self):
        for data in (
            b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", b"PK\x03\x04", packed(other="x"), docx("<w:p>"),
            packed(**{"word/document.xml": '<!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>'}),
            docx("<w:p><w:r>" * 20000 + "</w:r></w:p>" * 20000),
        ):
            self.unreadable("docx", data)
        with patch.object(documents, "_UNPACKED_LIMIT", 10000):
            self.unreadable("docx", docx(" " * 20000))
            self.assertEqual(self.text("docx", docx("<w:p><w:r><w:t>fits</w:t></w:r></w:p>")), "fits")

    def test_empty_document_has_no_text(self):
        self.assertEqual(extract_text("docx", docx("<w:p/>"), 10), ("", False))


if __name__ == "__main__":
    unittest.main()
