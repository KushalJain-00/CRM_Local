# services/adapters/_table.py — shared table→contacts mapping for the
# tabular adapters (csv/xlsx/xls). One implementation, one header-mapping
# engine (parse.py); adapters only differ in file decoding.
import os

from . import NormalizedContact, ExtractionResult


def contacts_from_table(path: str, table: dict, adapter: str) -> ExtractionResult:
    from services import parse
    name = os.path.basename(path)
    warnings: list[str] = []
    contacts: list[NormalizedContact] = []
    skipped = set()
    # Multi-sheet workbooks have per-sheet schemas — map headers per sheet,
    # not against the union (sheet 2's "E-mail" must not be swallowed by
    # sheet 1's already-claimed "Email").
    groups: dict[str, list[dict]] = {}
    for row in table["rows"]:
        groups.setdefault(row.get("_sheet") or "", []).append(row)
    for sheet, rows in groups.items():
        # Union of keys across all rows of the sheet — fallback-built rows
        # may carry different keys (e.g. a later row has City/Pincode).
        sheet_headers = list(dict.fromkeys(
            k for row in rows for k in row if not str(k).startswith("_")))
        mapping, unmatched, confidence = parse.map_headers(sheet_headers)
        tag = f"[{sheet}] " if len(groups) > 1 else ""
        if unmatched:
            warnings.append(f"{tag}columns without a local mapping: {', '.join(unmatched[:6])}")
        if not parse.has_identity_column(mapping):
            warnings.append(f"{tag}no email or phone column recognized by the local extractor")
            skipped.update((sheet, row.get("_row")) for row in rows)
            continue
        if confidence < 0.4:
            warnings.append(f"{tag}header-mapping confidence {int(confidence * 100)}%")
        for row in rows:
            c = parse.row_to_contact(row, mapping)
            if not c:
                skipped.add((sheet, row.get("_row")))
                continue
            contacts.append(NormalizedContact(
                **c,
                field_origin={key: "local" for key, value in c.items() if value},
                field_evidence={
                    key: {"excerpt": value[:500], "location": f"{sheet} row {row.get('_row')}",
                          "confidence": "high"}
                    for key, value in c.items() if value
                },
                source_file=name,
                source_row=row.get("_row"),
                source_sheet=sheet or None,
            ))
    return ExtractionResult(contacts=contacts, warnings=warnings,
                            adapter=adapter, local_only=True, table=table, skipped_rows=skipped)
