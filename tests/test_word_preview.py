"""Synthetic Word inputs for the offline conversion image."""

import io
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

from app import word_preview as word

WORD = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE = "http://schemas.openxmlformats.org/package/2006/relationships"
TYPES = """<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
<Override PartName="/word/settings.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.settings+xml"/>
</Types>"""
DOCUMENT = f"""<w:document xmlns:w="{WORD}" xmlns:r="{REL}"><w:body>
<w:p><w:r><w:t>Résumé Malmö</w:t></w:r></w:p>
<w:tbl><w:tblGrid><w:gridCol w:w="3600"/><w:gridCol w:w="3600"/></w:tblGrid>
<w:tr><w:tc><w:p><w:r><w:t>Year</w:t></w:r></w:p></w:tc>
<w:tc><w:p><w:r><w:t>2026</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
<w:p><w:hyperlink r:id="link"><w:r><w:t>Resource</w:t></w:r></w:hyperlink></w:p>
<w:p><w:r><w:br w:type="page"/><w:t>Second page</w:t></w:r></w:p>
</w:body></w:document>"""
RELS = f"""<Relationships xmlns="{PACKAGE}">
<Relationship Id="settings" Type="{REL}/settings" Target="settings.xml"/>
<Relationship Id="link" Type="{REL}/hyperlink" Target="https://example.invalid/" TargetMode="External"/>
</Relationships>"""


def docx(**extras: str) -> bytes:
    parts = {
        "[Content_Types].xml": TYPES,
        "_rels/.rels": f'<Relationships xmlns="{PACKAGE}"><Relationship Id="main" Type="{REL}/officeDocument" Target="word/document.xml"/></Relationships>',
        "word/document.xml": DOCUMENT,
        "word/_rels/document.xml.rels": RELS,
        "word/settings.xml": f'<w:settings xmlns:w="{WORD}"><w:updateFields w:val="true"/></w:settings>',
        **extras,
    }
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in parts.items():
            archive.writestr(name, payload)
    return output.getvalue()


@unittest.skipUnless(shutil.which("libreoffice"), "requires the offline preview image")
class WordPreviewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.file = self.folder / "input"
        self.commands: list[list[str]] = []

    def convert(self, data: bytes, kind: str = "docx") -> Path:
        self.file.write_bytes(data)
        job = Path(tempfile.mkdtemp(dir=self.folder))
        self.commands.clear()
        with self.file.open("rb") as source:

            def run(command: list[str]) -> bytes:
                self.commands.append(command)
                return subprocess.run(
                    command,
                    stdin=source,
                    capture_output=True,
                    check=True,
                    timeout=15,
                    env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
                ).stdout

            return word.convert(source.fileno(), kind, job, run)

    def assert_pages(self, pdf: Path):
        self.assertTrue(pdf.is_relative_to(self.folder))
        text = subprocess.run(
            ["pdftotext", "-enc", "UTF-8", str(pdf), "-"],
            capture_output=True,
            check=True,
            timeout=5,
        ).stdout.decode()
        pages = text.strip().split("\f")
        self.assertEqual(len(pages), 2)
        for label in ("Résumé Malmö", "Year", "2026", "Resource"):
            self.assertIn(label, pages[0])
        self.assertIn("Second page", pages[1])

    def test_modern_table_text_and_private_copy(self):
        printer = "word/printerSettings/printerSettings1.bin"
        data = docx(**{printer: "unused"})
        pdf = self.convert(data)
        self.assert_pages(pdf)
        self.assertEqual(data, self.file.read_bytes())
        with zipfile.ZipFile(pdf.with_suffix(".docx")) as clean:
            self.assertNotIn(printer, clean.namelist())
            self.assertNotIn(
                b"example.invalid", clean.read("word/_rels/document.xml.rels")
            )
            self.assertNotIn(b'"true"', clean.read("word/settings.xml"))
        self.assertIn(f"HOME={pdf.parent}", self.commands[-1])
        self.assertIn(
            f"-env:UserInstallation={(pdf.parent / 'profile').as_uri()}",
            self.commands[-1],
        )

    def test_word97_legacy_and_protected_flag(self):
        source = self.folder / "legacy.docx"
        source.write_bytes(docx())
        subprocess.run(
            [
                "libreoffice",
                f"-env:UserInstallation={(self.folder / 'writer').as_uri()}",
                "--headless",
                "--convert-to",
                "doc:MS Word 97",
                "--outdir",
                str(self.folder),
                str(source),
            ],
            env={"HOME": str(self.folder), "PATH": "/usr/bin:/bin"},
            capture_output=True,
            check=True,
            timeout=15,
        )
        data = source.with_suffix(".doc").read_bytes()
        self.assert_pages(self.convert(data, "doc"))
        protected = bytearray(data)
        protected[protected.index(b"\xec\xa5") + 11] |= 1
        self.assert_rejected(bytes(protected), "doc")
        self.assert_rejected(data, "docx")

    def assert_rejected(self, data: bytes, kind: str = "docx", status: int = 422):
        with self.assertRaises(word.InvalidDocument) as raised:
            self.convert(data, kind)
        self.assertEqual(raised.exception.status, status)
        self.assertEqual(
            len(self.commands), 1, "Writer must not run on rejected inputs"
        )

    def test_wrong_container_active_content_and_oversized_expansion(self):
        self.assert_rejected(b"not a document")
        self.assert_rejected(docx(), "doc")
        field = "<w:instrText>INCLUDE</w:instrText><w:instrText>TEXT</w:instrText>"
        invalid = [
            ("word/document.xml", "<workbook/>"),
            ("word/document.xml", "<!DOCTYPE test>" + DOCUMENT),
            ("word/document.xml", DOCUMENT.replace("<w:t>Year</w:t>", field)),
            ("word/_rels/document.xml.rels", RELS.replace("/hyperlink", "/image")),
            (
                "[Content_Types].xml",
                TYPES.replace("document.main", "document.macroEnabled.main"),
            ),
            ("word/vbaProject.bin", "placeholder"),
            ("../unexpected", "placeholder"),
        ]
        for name, content in invalid:
            with self.subTest(part=name):
                self.assert_rejected(docx(**{name: content}))
        self.assert_rejected(
            docx(**{"word/extra.xml": " " * (13 * 1024 * 1024)}), status=413
        )

    def test_input_limit_precedes_subprocesses(self):
        self.file.write_bytes(docx())
        run = Mock()
        with (
            self.file.open("rb") as source,
            patch.object(word, "INPUT_LIMIT", 32),
            self.assertRaises(word.InvalidDocument) as error,
        ):
            word.convert(source.fileno(), "docx", self.folder, run)
        self.assertEqual(error.exception.status, 413)
        run.assert_not_called()
