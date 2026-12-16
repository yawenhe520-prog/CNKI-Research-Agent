"""The editable download workbook selects from saved qualified records only."""
import json
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation

from app.exporter import spreadsheet_value
from app.models import Paper
from app.parser import ensure_paper_id
from app.review import load_papers
from app.utils import AgentError

SELECTION_COLUMNS = [
    "selected", "title", "authors", "first_author", "journal", "year",
    "composite_impact_factor", "comprehensive_impact_factor", "impact_factor_year",
    "is_cssci", "is_pkucore", "relevance_score", "detail_url", "download_status",
    "download_error", "local_file_path", "download_time", "paper_id",
]
DOWNLOAD_FIELDS = ["download_status", "download_error", "download_time", "local_file_path",
                   "filename", "file_size", "file_type"]


def parse_selected(value):
    if value is True or isinstance(value, str) and value.strip().upper() == "TRUE":
        return True
    if value is False or value is None or isinstance(value, str) and value.strip().upper() in {"FALSE", ""}:
        return False
    raise AgentError("selected must be the literal TRUE or FALSE; formulas and other values are not accepted.")


def qualified_papers(task):
    papers = load_papers(task)
    checkpoint = task / "checkpoint.json"
    for paper in papers:
        ensure_paper_id(paper)
    completed = set(json.loads(checkpoint.read_text())["completed_ids"]) if checkpoint.is_file() else {p.paper_id for p in papers}
    reviewed = task / "review_checkpoint.json"
    status = task / "review_status.json"
    if reviewed.is_file() and status.is_file():
        if json.loads(status.read_text())["status"] == "completed":
            current_ids = {p.paper_id for p in papers}
            papers = [Paper.model_validate(row) for row in json.loads(reviewed.read_text())["papers"] if row["paper_id"] in current_ids]
    records = {}
    for paper in papers:
        ensure_paper_id(paper)
        if paper.paper_id in completed and paper.filter_status == "qualified" and paper.source_type == "academic_journals_only":
            records[paper.paper_id] = paper
    return records


def selection_values(path):
    workbook = load_workbook(path, data_only=False)
    try:
        sheet = workbook["Download_Selection"]
        rows = sheet.iter_rows(values_only=True)
        columns = next(rows)
        if columns.count("selected") != 1 or columns.count("paper_id") != 1:
            raise AgentError("Selection workbook needs unique selected and paper_id columns.")
        selected_index, id_index = columns.index("selected"), columns.index("paper_id")
        result = {}
        for row in rows:
            if not any(value is not None for value in row):
                continue
            identity = row[id_index]
            if not isinstance(identity, str) or not identity or identity in result:
                raise AgentError("Missing or duplicate paper_id in download_selection.xlsx.")
            result[identity] = parse_selected(row[selected_index])
        return result
    except (KeyError, StopIteration):
        raise AgentError("Invalid download_selection.xlsx structure.") from None
    finally:
        workbook.close()


def write_table(path, sheet_name, columns, rows, *, editable_selection=False):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = sheet_name
    sheet.append(columns)
    from openpyxl.utils import get_column_letter
    for index, field in enumerate(columns, 1):
        sheet.column_dimensions[get_column_letter(index)].width = {
            "selected": 12, "title": 58, "authors": 26, "first_author": 18, "journal": 30,
            "year": 10, "abstract": 75, "detail_url": 50, "local_file_path": 55,
            "download_error": 38, "keywords": 38,
        }.get(field, 25)
        cell = sheet.cell(1, index)
        cell.font = Font(name="Arial", bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="24476B")
        cell.alignment = Alignment(wrap_text=True, vertical="center")
    sheet.row_dimensions[1].height = 42
    for number, record in enumerate(rows, 2):
        for column, field in enumerate(columns, 1):
            value = spreadsheet_value(record.get(field))
            cell = sheet.cell(number, column, value)
            if isinstance(value, str):
                cell.data_type = "s"
            cell.font = Font(name="Arial", size=11)
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            if field == "selected" and editable_selection:
                cell.fill = PatternFill("solid", fgColor="FFF2CC")
        sheet.row_dimensions[number].height = 64
    if editable_selection:
        validation = DataValidation(type="list", formula1='"TRUE,FALSE"', allow_blank=False)
        validation.error = "Enter TRUE or FALSE."
        validation.showErrorMessage = True
        sheet.add_data_validation(validation)
        validation.add(f"A2:A{max(2, sheet.max_row)}")
    sheet.freeze_panes = "C2"
    sheet.auto_filter.ref = sheet.dimensions
    sheet.sheet_view.showGridLines = False
    temporary = Path(path).with_suffix(".tmp.xlsx")
    workbook.save(temporary)
    workbook.close()
    temporary.chmod(0o600)
    temporary.replace(path)


def ensure_selection(task, papers=None, manifest=None):
    path = task / "download_selection.xlsx"
    if manifest is None and (task / "download_manifest.json").is_file():
        manifest = json.loads((task / "download_manifest.json").read_text())["papers"]
    records = qualified_papers(task) if papers is None else {
        ensure_paper_id(p): p for p in papers if p.filter_status == "qualified" and p.source_type == "academic_journals_only"
    }
    previous = selection_values(path) if path.is_file() else None
    rows = []
    for identity, paper in records.items():
        # Once a workbook exists, newly eligible rows require explicit selection.
        selected = previous.get(identity, False) if previous is not None else True
        row = paper.model_dump() | {"selected": selected, "download_status": "pending"}
        progress = (manifest or {}).get(identity, {})
        row.update({field: progress.get(field) for field in DOWNLOAD_FIELDS if field in progress})
        rows.append(row)
    write_table(path, "Download_Selection", SELECTION_COLUMNS, rows, editable_selection=True)
    return path


def read_selection(task):
    path = task / "download_selection.xlsx"
    if not path.is_file():
        ensure_selection(task)
    choices = selection_values(path)
    records = qualified_papers(task)
    if any(enabled and identity not in records for identity, enabled in choices.items()):
        raise AgentError("Selection contains a paper that is no longer qualified. Run export to refresh the selection workbook.")
    return [paper for identity, paper in records.items() if choices.get(identity, False)]
