"""Validate a Word file offline, then export it to a private, short-lived PDF."""

import io
import os
import posixpath
import re
import stat
import struct
import sys
import zipfile
from collections.abc import Callable
from pathlib import Path
from urllib.parse import unquote
from xml.etree import ElementTree as ET

from app.office import INPUT_LIMIT

_MIB = 1024 * 1024
_FILTERS = {"doc": "MS Word 97", "docx": "Office Open XML Text"}
_XML_PARTS = (".xml", ".rels", ".vml", ".svg")
_DOCUMENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
)
_WORD_NAMESPACES = {
    "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "http://purl.oclc.org/ooxml/wordprocessingml/main",
}
_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_ACTIVE_FIELD = rb"(?:INCLUDEPICTURE|INCLUDETEXT|IMPORT|DDEAUTO|DDE|LINK|DATABASE|EMBED|MACROBUTTON|RD)\b"
_PROFILE = b"""<?xml version="1.0" encoding="UTF-8"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry">
 <item oor:path="/org.openoffice.Office.Common/Security/Scripting">
  <prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop>
  <prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop>
  <prop oor:name="DisableActiveContent" oor:op="fuse"><value>true</value></prop>
  <prop oor:name="DisablePythonRuntime" oor:op="fuse"><value>true</value></prop>
  <prop oor:name="DisableOLEAutomation" oor:op="fuse"><value>true</value></prop>
  <prop oor:name="BlockUntrustedRefererLinks" oor:op="fuse"><value>true</value></prop>
 </item>
 <item oor:path="/org.openoffice.Office.Writer/Content/Update">
  <prop oor:name="Link" oor:op="fuse"><value>0</value></prop>
  <prop oor:name="Field" oor:op="fuse"><value>false</value></prop>
  <prop oor:name="Chart" oor:op="fuse"><value>false</value></prop>
 </item>
</oor:items>"""


class InvalidDocument(Exception):
    def __init__(self, status: int = 422):
        self.status = status


def _legacy(data: bytes) -> None:
    import olefile

    # Word 97-2003 uses a compound file with a WordDocument stream and one
    # table selected by its File Information Block. Restrict the directory to
    # passive Word streams, excluding embedded objects, VBA and encryption.
    allowed = {
        "WordDocument",
        "0Table",
        "1Table",
        "Data",
        "\x01CompObj",
        "\x01Ole",
        "\x05DocumentSummaryInformation",
        "\x05SummaryInformation",
    }
    if not data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        raise InvalidDocument
    with olefile.OleFileIO(
        io.BytesIO(data), raise_defects=olefile.DEFECT_INCORRECT
    ) as doc:
        entries = doc.listdir(streams=True, storages=True)
        if any(len(parts) != 1 or parts[0] not in allowed for parts in entries):
            raise InvalidDocument
        if not doc.exists("WordDocument") or doc.get_size("WordDocument") > len(data):
            raise InvalidDocument
        word = doc.openstream("WordDocument").read()
        magic, version, flags = struct.unpack_from("<HH6xH", word)
        # Reject templates, glossary documents, encryption and obfuscation.
        if magic != 0xA5EC or not 0xC1 <= version <= 0x112 or flags & 0x8103:
            raise InvalidDocument
        table = "1Table" if flags & 0x0200 else "0Table"
        if not doc.exists(table) or not doc.get_size(table):
            raise InvalidDocument
        # Field instructions can be stored in compressed text or UTF-16LE.
        if re.search(
            rb"\x13\s*" + _ACTIVE_FIELD, word.replace(b"\0", b""), re.IGNORECASE
        ):
            raise InvalidDocument


def _members(archive: zipfile.ZipFile) -> set[str]:
    names: set[str] = set()
    folded: set[str] = set()
    expanded = 0
    for entry in archive.infolist():
        name = entry.filename
        lower = name.casefold()
        expanded += entry.file_size
        if expanded > 96 * _MIB or entry.file_size > INPUT_LIMIT:
            raise InvalidDocument(413)
        if lower.endswith(_XML_PARTS) and entry.file_size > 12 * _MIB:
            raise InvalidDocument(413)
        # Some Word versions save binary printer settings even in plain
        # documents. Omit those parts and their relationships entirely.
        if re.fullmatch(r"word/printersettings/printersettings[0-9]*\.bin", lower):
            continue
        if (
            entry.orig_filename != name
            or len(name) > 512
            or lower in folded
            or any(c in name for c in ("\\", ":", "%"))
            or any(part in ("", ".", "..") for part in name.rstrip("/").split("/"))
            or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
            or entry.flag_bits & 1
            or stat.S_ISLNK(entry.external_attr >> 16)
            or lower.endswith((".bin", ".exe", ".js", ".html", ".rtf"))
            or any(
                item in lower
                for item in ("vbaproject", "vbadata", "activex/", "embeddings/")
            )
        ):
            raise InvalidDocument
        folded.add(lower)
        if not entry.is_dir():
            names.add(name)
    if not {"[Content_Types].xml", "_rels/.rels", "word/document.xml"} <= names:
        raise InvalidDocument
    return names


def _relationships(root: ET.Element, name: str, names: set[str]) -> None:
    if root.tag != f"{{{_REL_NS}}}Relationships":
        raise InvalidDocument
    # Writer expects the package relationship namespace as the default.
    ET.register_namespace("", _REL_NS)
    base = posixpath.dirname(posixpath.dirname(name))
    main = []
    for relation in list(root):
        if relation.tag != f"{{{_REL_NS}}}Relationship" or len(relation):
            raise InvalidDocument
        kind = relation.get("Type", "").rsplit("/", 1)[-1].lower()
        if kind in ("hyperlink", "printersettings"):
            # Keep the visible label, with no live link in the intermediate file.
            root.remove(relation)
            continue
        if relation.get("TargetMode", "Internal") != "Internal" or kind in (
            "attachedtemplate",
            "afchunk",
            "oleobject",
            "package",
            "control",
            "externallink",
            "vbaproject",
            "vbadata",
        ):
            raise InvalidDocument
        target = unquote(relation.get("Target", ""), errors="strict")
        resolved = posixpath.normpath(posixpath.join(base, target)).lstrip("/")
        if (
            target.startswith("//")
            or ":" in target
            or "\\" in target
            or resolved not in names
        ):
            raise InvalidDocument
        relation.set("Target", posixpath.relpath(resolved, base or "."))
        if kind == "officedocument":
            main.append(resolved)
    if name == "_rels/.rels" and main != ["word/document.xml"]:
        raise InvalidDocument


def _xml(name: str, payload: bytes, names: set[str]) -> bytes:
    from defusedxml.ElementTree import fromstring

    if payload.count(b"<") > 400_000:
        raise InvalidDocument(413)
    root = fromstring(payload, forbid_dtd=True)
    if name == "[Content_Types].xml":
        main = []
        for part in root:
            content = part.get("ContentType", "").lower()
            if any(
                active in content
                for active in ("macroenabled", "vba", "activex", "oleobject")
            ):
                raise InvalidDocument
            if part.get("PartName") == "/word/document.xml":
                main.append(content)
        if main != [_DOCUMENT_TYPE]:
            raise InvalidDocument
    if name.lower().endswith(".rels"):
        _relationships(root, name, names)
        return ET.tostring(root, encoding="utf-8", xml_declaration=True)
    if name == "word/document.xml" and not any(
        root.tag == f"{{{ns}}}document" and root.find(f"{{{ns}}}body") is not None
        for ns in _WORD_NAMESPACES
    ):
        raise InvalidDocument
    instructions = []
    changed = False
    for node in root.iter():
        local = node.tag.rsplit("}", 1)[-1].lower()
        if local in (
            "altchunk",
            "oleobject",
            "control",
            "attachedtemplate",
            "mailmerge",
            "subdoc",
            "script",
        ):
            raise InvalidDocument
        if local == "fldchar":
            # A single instruction may be split across several text runs.
            instructions.append(" ")
        if local in ("instrtext", "delinstrtext"):
            instructions.append(node.text or "")
        if local == "fldsimple":
            instructions.extend((" ", " ".join(node.attrib.values()), " "))
        if local == "updatefields":
            namespace = node.tag.rpartition("}")[0].removeprefix("{")
            if namespace not in _WORD_NAMESPACES:
                raise InvalidDocument
            ET.register_namespace("w", namespace)
            node.set(f"{{{namespace}}}val", "false")
            changed = True
        for key, value in node.attrib.items():
            if key.rsplit("}", 1)[-1].lower() in (
                "src",
                "href",
            ) and not value.startswith("#"):
                raise InvalidDocument
    if re.search(rb"\b" + _ACTIVE_FIELD, "".join(instructions).encode(), re.IGNORECASE):
        raise InvalidDocument
    return (
        ET.tostring(root, encoding="utf-8", xml_declaration=True)
        if changed
        else payload
    )


def _modern(data: bytes, output: Path) -> None:
    # Bound central directory allocation before ZipFile builds ZipInfo objects.
    end = data.rfind(b"PK\x05\x06", -65_557)
    if not data.startswith(b"PK\x03\x04") or end < 0:
        raise InvalidDocument
    disk, base, count, total, size, start, comment = struct.unpack_from(
        "<4H2IH", data, end + 4
    )
    if total > 2048 or size > _MIB:
        raise InvalidDocument(413)
    if (
        disk
        or base
        or count != total
        or start + size != end
        or end + 22 + comment != len(data)
        or data[end - 20 : end - 16] == b"PK\x06\x07"
    ):
        raise InvalidDocument
    with zipfile.ZipFile(io.BytesIO(data)) as source:
        if len(source.infolist()) != total:
            raise InvalidDocument
        names = _members(source)
        # Writer sees only the bounded, validated parts. Never extract archive
        # member paths to disk or forward ambiguous local headers to Writer.
        with zipfile.ZipFile(
            output, "x", zipfile.ZIP_DEFLATED, compresslevel=2
        ) as clean:
            for name in sorted(names):
                entry = source.getinfo(name)
                with source.open(entry) as member:
                    payload = member.read(entry.file_size + 1)
                if len(payload) != entry.file_size:
                    raise InvalidDocument
                if name.lower().endswith(_XML_PARTS):
                    payload = _xml(name, payload, names)
                clean.writestr(name, payload)


def _prepare(kind: str, output: Path) -> None:
    data = sys.stdin.buffer.read(INPUT_LIMIT + 1)
    if len(data) > INPUT_LIMIT:
        raise InvalidDocument(413)
    if kind == "docx":
        _modern(data, output)
    elif kind == "doc":
        _legacy(data)
        with output.open("xb") as stream:
            stream.write(data)
    else:
        raise InvalidDocument
    output.chmod(0o400)


def convert(
    fd: int, kind: str, directory: Path, run: Callable[[list[str]], bytes]
) -> Path:
    """Run validation and import inside the caller's bounded subprocess runner."""
    if kind not in _FILTERS:
        raise InvalidDocument
    if os.fstat(fd).st_size > INPUT_LIMIT:
        raise InvalidDocument(413)
    source = directory / f"source.{kind}"
    os.lseek(fd, 0, os.SEEK_SET)
    try:
        status = run(
            [sys.executable, "-B", "-m", "app.word_preview", kind, str(source)]
        )
    finally:
        os.lseek(fd, 0, os.SEEK_SET)
    if status != b"200":
        raise InvalidDocument(413 if status == b"413" else 422)
    profile = directory / "profile"
    user = profile / "user"
    user.mkdir(mode=0o700, parents=True)
    (user / "registrymodifications.xcu").write_bytes(_PROFILE)
    run(
        [
            "/usr/bin/env",
            f"HOME={directory}",
            f"TMPDIR={directory}",
            f"XDG_RUNTIME_DIR={directory}",
            "LC_ALL=C.UTF-8",
            "SAL_USE_VCLPLUGIN=svp",
            "/usr/bin/libreoffice",
            f"-env:UserInstallation={profile.as_uri()}",
            "--headless",
            "--nologo",
            "--norestore",
            "--nodefault",
            "--nofirststartwizard",
            f"--infilter={_FILTERS[kind]}",
            "--convert-to",
            "pdf:writer_pdf_Export",
            "--outdir",
            str(directory),
            str(source),
        ]
    )
    result = directory / "source.pdf"
    try:
        info = result.lstat()
        if not stat.S_ISREG(info.st_mode) or not info.st_size:
            raise InvalidDocument
        if info.st_size > 48 * _MIB:
            raise InvalidDocument(413)
        with result.open("rb") as pdf:
            if pdf.read(5) != b"%PDF-":
                raise InvalidDocument
    except FileNotFoundError:
        raise InvalidDocument from None
    return result


if __name__ == "__main__":
    os.umask(0o077)
    try:
        _prepare(sys.argv[1], Path(sys.argv[2]))
    except InvalidDocument as error:
        sys.stdout.write(str(error.status))
    except MemoryError:
        sys.stdout.write("413")
    except Exception:  # noqa: BLE001 - discard all untrusted parser diagnostics
        sys.stdout.write("422")
    else:
        sys.stdout.write("200")
