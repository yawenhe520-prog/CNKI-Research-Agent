import csv
import math
import re
import unicodedata
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from app.models import Paper

FIELDS = list(Paper.model_fields)


def spreadsheet_value(value, csv_output=False):
    if value is None:
        return "NA"
    if not isinstance(value, str):
        return value
    value = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", value)
    # CSV has no text cell type. Neutralize formula-like imported text for Excel.
    if csv_output and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def export_audit(papers, task):
    directory = task / "audit"
    directory.mkdir(exist_ok=True)
    for status in ("uncertain", "rejected"):
        path = directory / f"{status}.csv"
        temporary = path.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=FIELDS)
            writer.writeheader()
            for paper in papers:
                if paper.filter_status == status:
                    writer.writerow({key: spreadsheet_value(value, csv_output=True) for key, value in paper.model_dump().items()})
        temporary.replace(path)


def export_results(papers: list[Paper], task: Path):
    csv_path, excel_path = task / "literature.csv", task / "literature.xlsx"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS)
        writer.writeheader()
        for paper in papers:
            writer.writerow({key: spreadsheet_value(value, csv_output=True) for key, value in paper.model_dump().items()})

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Literature"
    sheet.append(FIELDS)
    for cell in sheet[1]:
        cell.font = Font(name="Arial", bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="24476B")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    widths = {"title": 55, "authors": 28, "first_author": 18, "journal": 32, "year": 10, "keywords": 36, "abstract": 85, "citation_count": 18, "detail_url": 65, "search_topic": 35, "search_keywords": 36, "retrieved_at": 30}
    widths.update(volume=12, issue=12, pages=18, doi=45, issn=18, cn_number=20, download_count=18)
    widths.update({field: 28 for field in FIELDS if field not in widths})
    for index, field in enumerate(FIELDS, 1):
        sheet.column_dimensions[get_column_letter(index)].width = widths[field]
    for row_index, paper in enumerate(papers, 2):
        max_lines = 1
        for column_index, (field, value) in enumerate(paper.model_dump().items(), 1):
            value = spreadsheet_value(value)
            cell = sheet.cell(row_index, column_index, value)
            if isinstance(value, str):
                cell.data_type = "s"  # Titles and abstracts are literal text, never formulas.
            cell.font = Font(name="Arial", size=11)
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            visual_width = sum(2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1 for char in str(value))
            max_lines = max(max_lines, math.ceil(visual_width / (widths[field] - 2)))
            if field == "detail_url" and value != "NA":
                cell.hyperlink = value
                cell.font = Font(name="Arial", size=11, color="0563C1", underline="single")
        sheet.row_dimensions[row_index].height = min(409, max(32, max_lines * 16 + 8))
    sheet.row_dimensions[1].height = 32
    sheet.freeze_panes = "B2"
    sheet.auto_filter.ref = sheet.dimensions
    sheet.sheet_view.showGridLines = False
    workbook.save(excel_path)
    workbook.close()
    return csv_path, excel_path


REVIEW_COLUMNS = ["selected", "title", "authors", "journal", "year", "citation_count", "download_count",
                  "composite_impact_factor", "comprehensive_impact_factor", "impact_factor_year", "impact_factor_type",
                  "is_cssci", "is_pkucore", "relevance_score", "relevance_reason", "final_score", "detail_url",
                  "review_status", "rejection_reason"]


def export_filter_report(papers, cache, task):
    from openpyxl.worksheet.datavalidation import DataValidation
    from app.journal_metrics import JournalMetric, normalize_journal_name

    workbook = Workbook()
    workbook.remove(workbook.active)
    # Full abstracts remain in literature.xlsx/CSV; keep the screening rows compact.
    fields = REVIEW_COLUMNS + [field for field in FIELDS if field not in REVIEW_COLUMNS and field != "abstract"]
    ordered = sorted(papers, key=lambda p: p.final_score if p.final_score is not None else -1, reverse=True)
    groups = [
        ("Selected", [p.model_dump() for p in ordered if p.review_status == "selected"], fields),
        ("Rejected", [p.model_dump() for p in ordered if p.review_status == "rejected"], fields),
        # Also list missing-IF records that have another primary status.
        ("Unknown_IF", [p.model_dump() for p in ordered if p.composite_impact_factor is None], fields),
        ("Manual_Review", [p.model_dump() for p in ordered if p.review_status == "manual_review"], fields),
    ]
    involved = {normalize_journal_name(p.journal) for p in papers}
    matched = [cache.find(p)[0] for p in papers]
    metrics = [m.model_dump() for m in cache.metrics if m.journal_name_normalized in involved or m in matched]
    groups.append(("Journal_Metrics", metrics, list(JournalMetric.model_fields)))
    for name, records, columns in groups:
        sheet = workbook.create_sheet(name)
        sheet.append(columns)
        widths = {"selected": 12, "title": 58, "authors": 27, "journal": 30, "journal_name": 30,
                  "year": 10, "relevance_reason": 65, "rejection_reason": 45, "abstract": 85,
                  "keywords": 42, "classification_evidence": 65, "detail_url": 60, "source_url": 60}
        for index, field in enumerate(columns, 1):
            sheet.column_dimensions[get_column_letter(index)].width = widths.get(field, 26)
            cell = sheet.cell(1, index)
            cell.font = Font(name="Arial", bold=True, color="FFFFFF", size=11)
            cell.fill = PatternFill("solid", fgColor="24476B")
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        sheet.row_dimensions[1].height = 48
        for row_index, record in enumerate(records, 2):
            max_lines = 1
            for col_index, field in enumerate(columns, 1):
                value = spreadsheet_value(record.get(field))
                cell = sheet.cell(row_index, col_index, value)
                if isinstance(value, str):
                    cell.data_type = "s"
                cell.font = Font(name="Arial", size=11)
                cell.alignment = Alignment(vertical="top", wrap_text=True)
                if field in {"composite_impact_factor", "comprehensive_impact_factor"}:
                    cell.number_format = "0.000"
                elif field in {"relevance_score", "final_score"}:
                    cell.number_format = "0.0"
                if field == "selected":
                    cell.fill = PatternFill("solid", fgColor="FFF2CC")
                if field in {"detail_url", "source_url", "impact_factor_source", "journal_source_url"} and value != "NA":
                    cell.hyperlink = value
                    cell.font = Font(name="Arial", size=11, color="0563C1", underline="single")
                # Long abstracts remain complete; Excel's native row-height limit applies.
                width = widths.get(field, 26)
                length = sum(2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1 for char in str(value))
                max_lines = max(max_lines, math.ceil(length / (width - 2)))
            sheet.row_dimensions[row_index].height = min(409, max(36, 16 * max_lines + 8))
        if "selected" in columns:
            validation = DataValidation(type="list", formula1='"TRUE,FALSE"', allow_blank=False)
            validation.errorTitle = "Choose TRUE or FALSE"
            validation.error = "Use TRUE or FALSE for selected."
            validation.showErrorMessage = True
            sheet.add_data_validation(validation)
            validation.add(f"A2:A{max(2, len(records) + 1)}")
        sheet.freeze_panes = "C2" if name != "Journal_Metrics" else "B2"
        sheet.auto_filter.ref = sheet.dimensions
        sheet.sheet_view.showGridLines = False
    path = task / "filter_report.xlsx"
    # Preserve a user's edited selections before a later review regenerates the report.
    if path.is_file():
        from datetime import datetime
        from shutil import copy2
        copy2(path, task / f"filter_report_previous_{datetime.now():%Y%m%d_%H%M%S_%f}.xlsx")
    temporary = task / "filter_report.tmp.xlsx"
    workbook.save(temporary)
    workbook.close()
    temporary.replace(path)
    return path
