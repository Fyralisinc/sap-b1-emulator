"""File projections of existing trade documents for partner export rehearsals."""

import csv
import json
import re
from xml.etree import ElementTree
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

from .query import _FIELDS
from .reporting import publish
from .trade import TABLES

_FIELD = re.compile(r"(header|line)\.[A-Za-z][A-Za-z0-9_]*\Z")
_XLSX_ESCAPE = re.compile(r"_x[0-9A-Fa-f]{4}_|[\x00-\x08\x0b-\x0d\x0e-\x1f\ufffe\uffff]")
_SHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PACKAGE_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


def _xlsx_cell(value):
    if value is None:
        return "<c/>"
    if type(value) is bool:
        return f'<c t="b"><v>{int(value)}</v></c>'
    if isinstance(value, (int, float)):
        return f"<c><v>{value}</v></c>"
    if len(value.encode("utf-16-le")) // 2 > 32767:
        raise ValueError("An XLSX cell exceeds the supported text length.")
    text = _XLSX_ESCAPE.sub(lambda match: "_x005F_" + match[0][1:] if len(match[0]) > 1
                            else f"_x{ord(match[0]):04X}_", value)
    return f'<c t="inlineStr"><is><t xml:space="preserve">{escape(text)}</t></is></c>'


def _write_xlsx(path, columns, rows):
    if len(columns) > 16384:
        raise ValueError("An XLSX worksheet supports at most 16384 columns.")
    with ZipFile(path, "w", compression=ZIP_DEFLATED) as workbook:
        workbook.writestr("[Content_Types].xml", """
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>""".strip())
        workbook.writestr("_rels/.rels", f'<Relationships xmlns="{_PACKAGE_NS}">'
                         f'<Relationship Id="rId1" Type="{_REL_NS}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        workbook.writestr("xl/workbook.xml", f'<workbook xmlns="{_SHEET_NS}" xmlns:r="{_REL_NS}">'
                         '<sheets><sheet name="Report" sheetId="1" r:id="rId1"/></sheets></workbook>')
        workbook.writestr("xl/_rels/workbook.xml.rels", f'<Relationships xmlns="{_PACKAGE_NS}">'
                         f'<Relationship Id="rId1" Type="{_REL_NS}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>')
        with workbook.open("xl/worksheets/sheet1.xml", "w", force_zip64=True) as sheet:
            sheet.write(f'<worksheet xmlns="{_SHEET_NS}"><sheetData><row>'.encode())
            sheet.write(("".join(map(_xlsx_cell, columns)) + "</row>").encode())
            for row_number, row in enumerate(rows, 2):
                if row_number > 1048576:
                    raise ValueError("An XLSX worksheet supports at most 1048576 rows.")
                sheet.write(("<row>" + "".join(_xlsx_cell(row[name]) for name in columns) + "</row>").encode())
            sheet.write(b"</sheetData></worksheet>")


def _project(documents, scope, selectors):
    for document in documents:
        for line in document["DocumentLines"] if scope == "line" else ({},):
            source = {"header": document, "line": line}
            row = {label: source[level].get(field) for label, (level, field) in selectors.items()}
            if any(isinstance(value, (list, dict)) for value in row.values()):
                raise ValueError("Custom export columns must select individual scalar fields.")
            yield row


def write_custom_export(store, company, profile, output):
    if not isinstance(profile, dict) or set(profile) - {"entity", "scope", "format", "columns", "delimiter", "null"}:
        raise ValueError("A custom export profile accepts entity, scope, format, columns, delimiter, and null.")
    entity, columns = profile.get("entity"), profile.get("columns")
    if not isinstance(entity, str) or entity not in TABLES or not isinstance(columns, dict) or not columns:
        raise ValueError("Select a trade document entity and at least one named output column.")
    row_scope = profile.get("scope", "line")
    format_name = profile.get("format", "csv")
    delimiter = profile.get("delimiter", ",")
    null_value = profile.get("null", "")
    if row_scope not in ("header", "line") or format_name not in ("csv", "jsonl", "xlsx"):
        raise ValueError("Choose header or line scope and csv, jsonl, or xlsx output.")
    if delimiter not in (",", ";", "\t", "|") or not isinstance(null_value, str):
        raise ValueError("Use a supported CSV delimiter and a text representation for null.")
    from .service import METADATA

    document_line = ElementTree.fromstring(METADATA).find(".//{*}ComplexType[@Name='DocumentLine']")
    configured = store.document_extensions(company, entity)
    known = {
        "header": set(_FIELDS[entity]) | configured.get("header", {}).keys(),
        "line": {node.attrib["Name"] for node in document_line} | configured.get("line", {}).keys(),
    }
    selectors = {}
    for label, path in columns.items():
        if (not label.strip() or len(label) > 128 or any(char in label for char in "\r\n\0")
                or not isinstance(path, str) or not _FIELD.fullmatch(path)):
            raise ValueError("Each output column needs a label and a field such as header.DocEntry.")
        scope, field = path.split(".", 1)
        if scope == "line" and row_scope == "header":
            raise ValueError("A header export cannot include line fields.")
        if field not in known[scope]:
            raise ValueError(f"Unknown output field {path}.")
        selectors[label] = scope, field
    rows = _project(store.list(company, entity), row_scope, selectors)
    with publish(output) as pending:
        if format_name == "xlsx":
            _write_xlsx(pending, columns, rows)
            return
        with pending.open("w", encoding="utf-8", newline="") as stream:
            if format_name == "csv":
                writer = csv.DictWriter(stream, columns, delimiter=delimiter)
                writer.writeheader()
                for row in rows:
                    writer.writerow({name: null_value if value is None else value for name, value in row.items()})
            else:
                for row in rows:
                    stream.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
