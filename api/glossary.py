"""Parsing and validation helpers for the Domain Glossary layer.

Kept free of Django imports so the CSV/Excel parsing rules can be unit
tested without a database and reused by both the admin API and management
commands.
"""

from __future__ import annotations

import csv
import io
import re


MAX_SYNONYMS = 30
MAX_SYNONYM_LENGTH = 120
MAX_TERM_LENGTH = 255
MAX_DEFINITION_LENGTH = 4000
MAX_IMPORT_ROWS = 1000
MAX_IMPORT_BYTES = 5 * 1024 * 1024

ALLOWED_IMPORT_EXTENSIONS = (".csv", ".xlsx", ".xls")

_SYNONYM_SEPARATORS = re.compile(r"[,،;\n|]+")

# Accept both English column names (the template shipped by the UI) and
# the Persian equivalents an admin may type in Excel.
COLUMN_ALIASES = {
    "term": ("term", "canonical", "اصطلاح", "واژه", "عبارت"),
    "synonyms": (
        "synonyms",
        "synonym",
        "abbreviations",
        "abbreviation",
        "alias",
        "aliases",
        "مترادف",
        "مترادفها",
        "مترادف‌های",
        "اختصار",
        "اختصارات",
    ),
    "definition": ("definition", "desc", "description", "تعریف", "توضیح"),
    "department_id": (
        "department_id",
        "department",
        "دپارتمان",
        "بخش",
        "واحد",
    ),
}


class GlossaryImportError(ValueError):
    """The uploaded file cannot be read or is outside the safety bounds."""


def _clean_cell(value) -> str:
    if value is None:
        return ""
    return str(value).strip()


def parse_synonyms(value) -> list[str]:
    """Turn a string or a list into a bounded, deduplicated synonym list.

    Persian admins commonly separate alternatives with `،` or `;` inside a
    single Excel cell, while the JSON API sends a real list. Both are
    accepted and normalised to the same representation.
    """

    if value is None:
        return []

    if isinstance(value, (list, tuple, set)):
        parts = [_clean_cell(item) for item in value]
    else:
        parts = [
            _clean_cell(part)
            for part in _SYNONYM_SEPARATORS.split(_clean_cell(value))
        ]

    result = []
    seen = set()

    for part in parts:
        if not part or len(part) > MAX_SYNONYM_LENGTH:
            continue
        key = part.casefold()
        if key in seen or key == "":
            continue
        seen.add(key)
        result.append(part)
        if len(result) >= MAX_SYNONYMS:
            break

    return result


def normalize_headers(headers) -> dict[str, str]:
    """Map raw spreadsheet column names to canonical field names."""

    normalized = {}
    for index, header in enumerate(headers):
        raw = _clean_cell(header).casefold()
        if not raw:
            continue
        for canonical, aliases in COLUMN_ALIASES.items():
            if raw in aliases and canonical not in normalized:
                normalized[canonical] = _clean_cell(header)
                break
    return normalized


def _rows_from_csv(content: bytes) -> list[dict]:
    text = content.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise GlossaryImportError("The CSV file has no header row.")
    return [dict(row) for row in reader]


def _rows_from_excel(content: bytes, extension: str) -> list[dict]:
    try:
        import pandas as pd
    except ImportError as exc:
        raise GlossaryImportError(
            "Excel import requires pandas and openpyxl."
        ) from exc

    engine = "xlrd" if extension == ".xls" else "openpyxl"

    try:
        frame = pd.read_excel(
            io.BytesIO(content),
            engine=engine,
            dtype=str,
            keep_default_na=False,
        )
    except Exception as exc:
        raise GlossaryImportError(
            f"Could not read the Excel file: {exc}"
        ) from exc

    return frame.to_dict(orient="records")


def parse_glossary_file(content: bytes, filename: str):
    """Parse an uploaded CSV/Excel file into `(rows, errors)`.

    Returns a list of validated row dicts and a list of per-row error
    dicts. One bad row never aborts a valid batch: the admin sees exactly
    which row to fix and the remaining terms are still imported.
    """

    name = (filename or "").lower()
    extension = next(
        (ext for ext in ALLOWED_IMPORT_EXTENSIONS if name.endswith(ext)),
        None,
    )

    if extension is None:
        raise GlossaryImportError(
            "Only CSV and Excel (.xlsx, .xls) files are allowed."
        )

    if len(content) > MAX_IMPORT_BYTES:
        raise GlossaryImportError("The glossary file is too large (max 5 MB).")

    if not content.strip():
        raise GlossaryImportError("The uploaded file is empty.")

    raw_rows = (
        _rows_from_csv(content)
        if extension == ".csv"
        else _rows_from_excel(content, extension)
    )

    if len(raw_rows) > MAX_IMPORT_ROWS:
        raise GlossaryImportError(
            f"The file has more than {MAX_IMPORT_ROWS} rows."
        )

    if not raw_rows:
        return [], [{"row": 0, "message": "The file contains no data rows."}]

    header_map = normalize_headers(raw_rows[0].keys())
    if "term" not in header_map:
        raise GlossaryImportError(
            "The file must contain a 'term' column."
        )

    rows = []
    errors = []

    for index, raw in enumerate(raw_rows, start=2):
        get = lambda field: _clean_cell(raw.get(header_map.get(field, "")))  # noqa: E731

        term = get("term")
        if not term:
            errors.append({"row": index, "message": "term is required."})
            continue
        if len(term) > MAX_TERM_LENGTH:
            errors.append(
                {"row": index, "message": "term is too long (max 255)."}
            )
            continue

        definition = get("definition")
        if len(definition) > MAX_DEFINITION_LENGTH:
            errors.append(
                {
                    "row": index,
                    "message": "definition is too long (max 4000).",
                }
            )
            continue

        rows.append(
            {
                "row": index,
                "term": term,
                "synonyms": parse_synonyms(get("synonyms")),
                "definition": definition,
                "department_ref": get("department_id"),
            }
        )

    return rows, errors


def serialize_glossary(entry) -> dict:
    """Consistent JSON shape for list, detail and bulk import responses."""

    return {
        "id": entry.id,
        "tenant_id": entry.tenant_id,
        "department_id": entry.department_id,
        "term": entry.term,
        "synonyms": entry.synonyms or [],
        "definition": entry.definition,
        "created_at": entry.created_at.isoformat() if entry.created_at else None,
        "updated_at": entry.updated_at.isoformat() if entry.updated_at else None,
    }
