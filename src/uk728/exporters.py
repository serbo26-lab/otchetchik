from __future__ import annotations

from contextlib import contextmanager
from copy import copy
from math import ceil
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from .db import load_report_bundle
from .report_review import validate_export_numbers
from .signing_export import append_excel, append_pdf, append_word
from .paths import export_dir, safe_filename
from .utils import (
    balance_text, claim_count, finite_total, format_date, is_full_year, money,
    record_id, to_float, validate_claim_counts, validate_xlsx_text,
)

OWNER_PAYER_TYPE = "Собственники"
REPORT_TITLE = "ОТЧЕТ"
REPORT_SUBTITLE = "о деятельности по управлению многоквартирным домом"
CONTENT_HEADING = "1. За отчетный период выполнены следующие работы (оказаны следующие услуги) по содержанию общего имущества собственников помещений в многоквартирном доме:"
TOTAL_LABEL = "ИТОГО"
NUMBER_LABEL = "N п/п"
REPAIR_HEADING = "2. За отчетный период выполнены следующие работы по текущему ремонту общего имущества собственников помещений в многоквартирном доме:"
MANAGEMENT_HEADING = "3. Стоимость услуг по управлению многоквартирным домом, оказанных за отчетный период:"
CLAIMS_HEADING = (
    "4. Сведения о претензионно-исковой работе в отношении собственников и "
    "нанимателей помещений в многоквартирном доме, имеющих задолженность по "
    "оплате за жилое помещение и (или) коммунальные услуги:"
)
FINANCIAL_HEADING = (
    "5. Сведения о начислениях лица, осуществляющего управление многоквартирным "
    "домом, собственникам и нанимателям помещений в многоквартирном доме за "
    "выполненные работы (оказанные услуги) по содержанию, управлению и текущему "
    "ремонту общего имущества многоквартирного дома, в том числе за оказанные "
    "дополнительные услуги (оказываемые на основании решений общего собрания "
    "собственников помещений в многоквартирном доме), о поступлении средств от "
    "собственников и нанимателей помещений в многоквартирном доме за указанные "
    "работы (услуги) за отчетный период:"
)
OWNER_PAYMENTS_LABEL = "Платежи собственников помещений в многоквартирном доме"
TENANT_PAYMENTS_LABEL = "Платежи нанимателей помещений в многоквартирном доме"
PAYMENT_TYPE_LABEL = "Вид платежа"
WORD_TABLE_STYLE = "Table Grid"
CONTENT_HEADERS = [NUMBER_LABEL, "Наименование работы (услуги)", "Единица измерения работы (услуги)",
                   "Цена (стоимость) единицы работы (услуги), руб.",
                   "Количество единиц работы (оказанной услуги)",
                   "Стоимость работы (оказанной услуги), руб. (произведение граф 4 и 5)",
                   "Количество единиц работы (оказанной услуги)",
                   "Стоимость работы (оказанной услуги), руб. (произведение граф 4 и 7)"]
REPAIR_HEADERS = [NUMBER_LABEL, "Наименование работы", "Основание проведения работы",
                  "Стоимость работы по текущему ремонту общего имущества, руб.",
                  "Объем выполненных работ с единицами измерения",
                  "Реквизиты акта выполненных работ или адрес сайта в информационно-телекоммуникационной сети «Интернет», где размещен такой акт, при наличии подписанного акта"]
CLAIMS_HEADERS = [NUMBER_LABEL, "Количество направленных претензий потребителям-должникам",
                  "Количество направленных исковых заявлений, заявлений на выдачу судебного приказа",
                  "Общая сумма поступивших денежных средств по исковым заявлениям и судебным приказам, "
                  "поданным в отчетном периоде и исполненным в принудительном порядке, "
                  "в том числе исполненных после отчетного периода, руб."]
FINANCIAL_HEADERS = [NUMBER_LABEL, PAYMENT_TYPE_LABEL, "Задолженность на начало отчетного периода, руб.",
                     "Размер начисленных средств, руб.", "Размер поступивших средств, руб.",
                     "Задолженность на 1 января периода, следующего за отчетным, руб."]
AREA_LABEL = ("Общая площадь жилых и нежилых помещений в многоквартирном доме, "
              "принадлежащих собственникам жилых и нежилых помещений")
AREA_QUALIFIER = "(без учета помещений, входящих в состав общего имущества многоквартирного дома)"
REPAIR_ACCRUAL_LABEL = (
    "Общий объем денежных средств, подлежащий внесению собственниками помещений в многоквартирном доме "
    "в качестве платы за текущий ремонт общего имущества многоквартирного дома в составе платы "
    "за содержание жилого помещения, за отчетный период"
)


def _area_line(house):
    return f"{AREA_LABEL} {AREA_QUALIFIER}: {money(house.get('total_area', 0))} м²"


def _repair_accrual_line(report):
    return f"{REPAIR_ACCRUAL_LABEL}: {money(report.get('repair_accrual'))} руб."


def _row_height(values, widths, *, minimum=18):
    # Excel does not auto-fit merged cells; estimate wrapped lines conservatively.
    lines = max((sum(max(1, ceil(len(part) / max(1, int(width * .85))))
                     for part in str(value or "").split("\n"))
                 for value, width in zip(values, widths)), default=1)
    return min(409, max(minimum, 14 * lines + 8))


def _fit_pdf_columns(widths, available):
    total = sum(widths)
    return [width * min(1, available / total) for width in widths]


def _pdf_font():
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    for path in (
        Path("C:/Windows/Fonts/arial.ttf"), Path("C:/Windows/Fonts/times.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf"),
    ):
        if path.is_file():
            pdfmetrics.registerFont(TTFont("UKFont", str(path)))
            return "UKFont"
    raise ValueError("Не найден шрифт с поддержкой кириллицы для PDF.")


@contextmanager
def _new_export_path(base: Path):
    """Reserve a new name atomically; never overwrite an earlier export.

    Reserve only when ready to write. If generation fails, remove only the
    file reserved by this operation, leaving every previous export intact.
    """
    index = 1
    while True:
        candidate = base if index == 1 else base.with_name(
            f"{base.stem}_{index}{base.suffix}"
        )
        try:
            candidate.open("xb").close()
        except FileExistsError:
            index += 1
            continue
        break
    try:
        yield candidate
    except BaseException:
        candidate.unlink(missing_ok=True)
        raise


def _period_line(report: dict[str, Any]) -> str:
    try:
        year = int(report.get("year") or 0)
    except (ValueError, TypeError, OverflowError):
        year = 0
    start = report.get("period_start") or ""
    end = report.get("period_end") or ""
    show = bool(report.get("show_period_note"))
    if start and end and (show or not is_full_year(year, start, end)):
        return f"Фактический период управления: с {format_date(start)} по {format_date(end)}"
    return ""




def _management_cost(bundle: dict[str, Any]) -> float:
    # Only the stored official total is exported. A zero can be an explicit
    # managerial decision; internal detail is transferred via the UI's
    # "Посчитать из строк ниже" action, never implicitly at export time.
    return to_float(bundle.get("report", {}).get("management_cost"))


def _financial_rows(bundle: dict[str, Any]) -> list[dict[str, Any]]:
    # Appendix 2 has two numbered payer rows even when a payer has zeroes.
    # A missing legacy record is unknown, not evidence of a zero balance.
    by_payer = {}
    for fin in bundle["financials"]:
        payer = fin.get("payer_type") or ""
        if payer not in (OWNER_PAYER_TYPE, "Наниматели"):
            raise ValueError(
                "Невозможно сформировать форму 728/пр: "
                f"неизвестный вид плательщика «{payer}»."
            )
        if payer in by_payer:
            raise ValueError("В отчете повторяется вид плательщика.")
        by_payer[payer] = fin
    return [by_payer.get(payer, {"payer_type": payer})
            for payer in (OWNER_PAYER_TYPE, "Наниматели")]


def _content_rows(bundle: dict[str, Any]) -> list[list[Any]]:
    content_data = []
    total_plan = finite_total(item.get("plan_cost") for item in bundle["content"])
    total_actual = finite_total(item.get("actual_cost") for item in bundle["content"])
    for i, item in enumerate(bundle["content"], 1):
        plan_cost = to_float(item.get("plan_cost"))
        actual_cost = to_float(item.get("actual_cost"))
        content_data.append([i, item.get("name", ""), item.get("unit", ""), money(item.get("unit_price")), money(item.get("plan_qty")), money(plan_cost), money(item.get("actual_qty")), money(actual_cost)])
    content_data.append([TOTAL_LABEL, "", "", "", "-", money(total_plan), "-", money(total_actual)])
    return content_data


def _repair_rows(bundle: dict[str, Any]) -> list[list[Any]]:
    repair_data = []
    total_repair = finite_total(item.get("cost") for item in bundle["repair"])
    for i, item in enumerate(bundle["repair"], 1):
        repair_data.append([i, item.get("name", ""), item.get("basis", ""), money(item.get("cost")), item.get("volume", ""), item.get("act_details", "")])
    repair_data.append([TOTAL_LABEL, "", "", money(total_repair), "-", "-"])
    return repair_data


def _financial_table_rows(bundle: dict[str, Any]) -> list[list[Any]]:
    fin_rows = _financial_rows(bundle)
    fin_data = []
    total = {key: finite_total(fin.get(key) for fin in fin_rows)
             for key in ("debt_start", "accrued", "paid", "debt_end")}
    for i, fin in enumerate(fin_rows, 1):
        name = OWNER_PAYMENTS_LABEL if fin.get("payer_type") == OWNER_PAYER_TYPE else TENANT_PAYMENTS_LABEL
        amounts = [money(fin[key]) if key in fin else ""
                   for key in ("debt_start", "accrued", "paid", "debt_end")]
        fin_data.append([i, name, *amounts])
    fin_data.append([TOTAL_LABEL, "", money(total["debt_start"]), money(total["accrued"]), money(total["paid"]), money(total["debt_end"])])
    return fin_data


def _header_layout(headers):
    """Shared header matrix and zero-based merged-cell rectangles (row, col)."""
    if headers == CONTENT_HEADERS:
        rows = [list(headers[:4]) + ["По перечню работ (услуг)", "", "Выполнено", ""],
                [""] * 4 + list(headers[4:]),
                list(range(1, 9))]
        spans = [(0, c, 1, c) for c in range(4)] + [(0, 4, 0, 5), (0, 6, 0, 7)]
        return rows, spans
    rows = [list(headers)]
    if headers in (REPAIR_HEADERS, CLAIMS_HEADERS, FINANCIAL_HEADERS):
        rows.append(list(range(1, len(headers) + 1)))
    return rows, []


def _total_span(headers, data, header_count):
    for columns, end in ((CONTENT_HEADERS, 3), (REPAIR_HEADERS, 2), (FINANCIAL_HEADERS, 1)):
        if headers == columns and data and data[-1][0] == TOTAL_LABEL:
            row = header_count + len(data) - 1
            return [(row, 0, row, end)]
    return []


def _word_table(doc, headers, rows):
    """Write report rows and the final totals row without changing blank cells."""
    from docx.oxml import OxmlElement
    from docx.shared import Mm

    header_rows, spans = _header_layout(headers)
    tbl = doc.add_table(rows=len(header_rows), cols=len(headers))
    tbl.style = WORD_TABLE_STYLE
    tbl.autofit = False
    proportions = {
        8: (10, 54, 13, 20, 20, 24, 20, 25),
        6: (10, 48, 34, 24, 28, 42),
        4: (12, 50, 74, 50),
    }
    weights = proportions[len(headers)]
    page = doc.sections[0]
    available = (page.page_width - page.left_margin - page.right_margin) / 36000
    widths = [Mm(available * weight / sum(weights)) for weight in weights]
    for column, width in zip(tbl.columns, widths):
        column.width = width
    for row, values in zip(tbl.rows, header_rows):
        for cell, width, value in zip(row.cells, widths, values):
            cell.width = width
            cell.text = str(value)
        row._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
    for r1, c1, r2, c2 in spans:
        tbl.cell(r1, c1).merge(tbl.cell(r2, c2))
    for values in rows[:-1]:
        row = tbl.add_row().cells
        for i, value in enumerate(values):
            row[i].width = widths[i]
            row[i].text = str(value)
    row = tbl.add_row().cells
    for i, value in enumerate(rows[-1]):
        row[i].width = widths[i]
        if value != "":
            row[i].text = str(value)
    for r1, c1, r2, c2 in _total_span(headers, rows, len(header_rows)):
        tbl.cell(r1, c1).merge(tbl.cell(r2, c2))


def _xlsx_cell(ws, row, column, value):
    validate_xlsx_text(value)
    # Excel stores only 15 significant decimal digits exactly.
    if type(value) is int and abs(value) >= 10**15:
        value = str(value)
    cell = ws.cell(row, column, value)
    if isinstance(value, str):
        # Includes formula-like strings and Excel's reserved error tokens.
        cell.data_type = "s"
    return cell


def _claims_row(bundle):
    claims = bundle.get("claims") or {}
    return [1, claim_count(claims.get("pretensions_count")),
            claim_count(claims.get("lawsuits_count")), money(claims.get("recovered_amount"))]


def _write_xlsx_table(ws, r, headers, data, widths_count, styles):
    from openpyxl.styles import Alignment
    from openpyxl.utils import get_column_letter

    bold, header_fill, border, normal = styles
    widths = [ws.column_dimensions[get_column_letter(c)].width for c in range(1, widths_count + 1)]
    start = r
    header_rows, spans = _header_layout(headers)
    for values in header_rows:
        for c, value in enumerate(values, 1):
            cell = ws.cell(r, c, value)
            cell.font = bold
            cell.fill = header_fill
            cell.border = border
            cell.alignment = Alignment(wrap_text=True, horizontal="center", vertical="center")
        ws.row_dimensions[r].height = _row_height(values, widths, minimum=18 if values[0] == 1 else 42)
        r += 1
    for r1, c1, r2, c2 in spans:
        ws.merge_cells(start_row=start+r1, start_column=c1+1, end_row=start+r2, end_column=c2+1)
    for row_data in data:
        for c, value in enumerate(row_data, 1):
            cell = _xlsx_cell(ws, r, c, value)
            cell.font = normal
            cell.border = border
            cell.alignment = Alignment(wrap_text=True, vertical="top")
        ws.row_dimensions[r].height = _row_height(row_data, widths)
        r += 1
    for r1, c1, r2, c2 in _total_span(headers, data, len(header_rows)):
        ws.merge_cells(start_row=start+r1, start_column=c1+1, end_row=start+r2, end_column=c2+1)
    if not data:
        for c in range(1, widths_count + 1):
            cell = ws.cell(r, c, "")
            cell.border = border
        r += 1
    return r


def _export_bundle(report_id: int, bundle: dict[str, Any] | None) -> dict[str, Any]:
    if bundle is None:
        bundle = load_report_bundle(report_id)
    if bundle["report"]["id"] != report_id:
        raise ValueError("Снимок относится к другому отчету.")
    year = record_id(bundle["report"].get("year"))
    if not 2000 <= year <= 2100:
        raise ValueError("Некорректный отчетный год.")
    validate_claim_counts(bundle.get("claims") or {})
    validate_export_numbers(bundle)
    return bundle


def export_xlsx(report_id: int, *, bundle: dict[str, Any] | None = None) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    bundle = _export_bundle(report_id, bundle)
    report = bundle["report"]
    company = bundle["company"]
    house = bundle["house"]
    out_dir = export_dir(company.get("name", "УО"), report.get("year", "год"), house.get("address", "дом"))
    out_path = out_dir / f"Отчет_728_{safe_filename(str(house.get('address','дом')), 'дом', 55)}_{report.get('year')}_отчет-{report_id}.xlsx"

    wb = Workbook()
    ws = wb.active
    ws.title = "Отчет 728пр"
    ws.page_setup.orientation = "portrait"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.page_margins.left = 0.3
    ws.page_margins.right = 0.3
    ws.page_margins.top = 0.4
    ws.page_margins.bottom = 0.4

    thin = Side(style="thin", color="333333")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    header_fill = PatternFill("solid", fgColor="E9EEF7")
    bold = Font(name="Arial", size=10, bold=True)
    normal = Font(name="Arial", size=10)

    for col, width in enumerate([6, 28, 12, 14, 16, 16, 16, 16], 1):
        ws.column_dimensions[get_column_letter(col)].width = width

    r = 1

    def merge_text(text: str, size: int = 10, is_bold: bool = False, rows: int = 1):
        nonlocal r
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=8)
        cell = _xlsx_cell(ws, r, 1, text)
        cell.font = Font(name="Arial", size=size, bold=is_bold)
        cell.alignment = Alignment(wrap_text=True, horizontal="center", vertical="center")
        ws.row_dimensions[r].height = _row_height([text], [124], minimum=max(18, 15 * rows))
        r += 1

    def section(text: str):
        nonlocal r
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=8)
        cell = ws.cell(r, 1, text)
        cell.font = bold
        cell.fill = header_fill
        cell.alignment = Alignment(wrap_text=True, vertical="center")
        ws.row_dimensions[r].height = _row_height([text], [124])
        r += 1

    def table(headers: list[str], data: list[list[Any]], widths_count: int):
        nonlocal r
        r = _write_xlsx_table(ws, r, headers, data, widths_count, (bold, header_fill, border, normal))

    merge_text(REPORT_TITLE, 14, True)
    merge_text(REPORT_SUBTITLE, 12, True)
    merge_text(f"по адресу: {house.get('address','')}", 10, False, 2)
    merge_text(f"за {report.get('year','____')} год", 10, True)
    line = _period_line(report)
    if line:
        merge_text(line, 10, False)
    merge_text(str(company.get("name", "")), 10)
    merge_text(f"Адрес приема населения: {company.get('reception_address','')}", 10)
    merge_text(f"ОГРН/ИНН: {company.get('ogrn_inn','')}", 10)
    merge_text(f"Лицо, уполномоченное давать разъяснения: {company.get('report_person','')}", 10)
    merge_text(str(company.get("report_contact", "")), 10)
    merge_text(_area_line(house), 10)
    merge_text(f"Дата размещения отчета: {format_date(report.get('publish_date')) or '________________'}", 10)
    r += 1

    section(CONTENT_HEADING)
    content_data = _content_rows(bundle)
    table(CONTENT_HEADERS, content_data, 8)
    r += 1

    section(REPAIR_HEADING)
    merge_text(f"Остаток (перерасход, сальдо) на 1 января отчетного периода: {balance_text(report.get('repair_start_balance'))}", 10)
    merge_text(_repair_accrual_line(report), 10)
    merge_text(f"Стоимость работ по текущему ремонту, выполненных за отчетный период: {money(report.get('repair_work_cost'))} руб.", 10)
    merge_text(f"Остаток (перерасход, сальдо) на 31 декабря отчетного периода: {balance_text(report.get('repair_end_balance'))}", 10)
    repair_data = _repair_rows(bundle)
    table(REPAIR_HEADERS, repair_data, 6)
    r += 1

    section(MANAGEMENT_HEADING)
    merge_text(f"{money(_management_cost(bundle))} руб.", 10, True)
    r += 1

    section(CLAIMS_HEADING)
    table(CLAIMS_HEADERS, [_claims_row(bundle)], 4)
    r += 1

    section(FINANCIAL_HEADING)
    fin_data = _financial_table_rows(bundle)
    table(FINANCIAL_HEADERS, fin_data, 6)

    append_excel(ws, r + 1, bundle)

    for row in ws.iter_rows():
        for cell in row:
            alignment = copy(cell.alignment)
            alignment.wrap_text = True
            alignment.vertical = "top"
            cell.alignment = alignment
    with _new_export_path(out_path) as target:
        wb.save(target)
    return target


def export_docx(report_id: int, *, bundle: dict[str, Any] | None = None) -> Path:
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Mm, Pt

    bundle = _export_bundle(report_id, bundle)
    report = bundle["report"]
    company = bundle["company"]
    house = bundle["house"]
    out_dir = export_dir(company.get("name", "УО"), report.get("year", "год"), house.get("address", "дом"))
    out_path = out_dir / f"Отчет_728_{safe_filename(str(house.get('address','дом')), 'дом', 55)}_{report.get('year')}_отчет-{report_id}.docx"

    doc = Document()
    page = doc.sections[0]
    page.page_width = Mm(210)
    page.page_height = Mm(297)
    page.left_margin = page.right_margin = Mm(12)
    page.top_margin = page.bottom_margin = Mm(12)
    style = doc.styles["Normal"]
    style.font.name = "Arial"
    style.font.size = Pt(10)

    def p(text: str, bold: bool = False, center: bool = False):
        para = doc.add_paragraph()
        run = para.add_run(text)
        run.bold = bold
        para.alignment = WD_ALIGN_PARAGRAPH.CENTER if center else WD_ALIGN_PARAGRAPH.LEFT
        return para

    p(REPORT_TITLE, True, True)
    p(REPORT_SUBTITLE, True, True)
    p(f"по адресу: {house.get('address','')}", False, True)
    p(f"за {report.get('year','____')} год", True, True)
    line = _period_line(report)
    if line:
        p(line, False, True)
    p(company.get("name", ""), False, True)
    p(f"Адрес приема населения: {company.get('reception_address','')}")
    p(f"ОГРН/ИНН: {company.get('ogrn_inn','')}")
    p(f"Лицо, уполномоченное давать разъяснения: {company.get('report_person','')}")
    p(str(company.get("report_contact", "")))
    p(_area_line(house))
    p(f"Дата размещения отчета: {format_date(report.get('publish_date')) or '________________'}")

    p(CONTENT_HEADING, True)
    _word_table(doc, CONTENT_HEADERS, _content_rows(bundle))

    p(REPAIR_HEADING, True)
    p(f"Остаток (перерасход, сальдо) на 1 января отчетного периода: {balance_text(report.get('repair_start_balance'))}")
    p(_repair_accrual_line(report))
    p(f"Стоимость работ по текущему ремонту, выполненных за отчетный период: {money(report.get('repair_work_cost'))} руб.")
    p(f"Остаток (перерасход, сальдо) на 31 декабря отчетного периода: {balance_text(report.get('repair_end_balance'))}")
    _word_table(doc, REPAIR_HEADERS, _repair_rows(bundle))

    p(MANAGEMENT_HEADING, True)
    p(f"{money(_management_cost(bundle))} руб.")

    p(CLAIMS_HEADING, True)
    _word_table(doc, CLAIMS_HEADERS, [_claims_row(bundle)])

    p(FINANCIAL_HEADING, True)
    _word_table(doc, FINANCIAL_HEADERS, _financial_table_rows(bundle))
    append_word(doc, bundle)
    with _new_export_path(out_path) as target:
        doc.save(target)
    return target


def export_pdf(report_id: int, *, bundle: dict[str, Any] | None = None) -> Path:
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_LEFT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import CondPageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    bundle = _export_bundle(report_id, bundle)
    font_name = _pdf_font()
    report = bundle["report"]
    company = bundle["company"]
    house = bundle["house"]
    out_dir = export_dir(company.get("name", "УО"), report.get("year", "год"), house.get("address", "дом"))
    out_path = out_dir / f"Отчет_728_{safe_filename(str(house.get('address','дом')), 'дом', 55)}_{report.get('year')}_отчет-{report_id}.pdf"

    doc = SimpleDocTemplate(str(out_path), pagesize=A4, leftMargin=12*mm, rightMargin=12*mm, topMargin=12*mm, bottomMargin=12*mm)
    styles = getSampleStyleSheet()
    normal = ParagraphStyle("NormalRU", parent=styles["Normal"], fontName=font_name, fontSize=8.5, leading=10, alignment=TA_LEFT)
    title = ParagraphStyle("TitleRU", parent=normal, fontName=font_name, fontSize=12, leading=14, alignment=TA_CENTER, spaceAfter=4)
    section = ParagraphStyle("SectionRU", parent=normal, fontName=font_name, fontSize=9, leading=11, spaceBefore=6, spaceAfter=4)
    standalone_section = ParagraphStyle("StandaloneSectionRU", parent=section, keepWithNext=True)
    header = ParagraphStyle("HeaderRU", parent=normal, fontSize=8, leading=9.5,
                            splitLongWords=True, embeddedHyphenation=1)

    elems = []
    def paragraph(txt, st=normal):
        return Paragraph(escape(str(txt)).replace("\n", "<br/>"), st)
    elems += [paragraph(REPORT_TITLE, title), paragraph(REPORT_SUBTITLE, title), paragraph(f"по адресу: {house.get('address','')}", title), paragraph(f"за {report.get('year','____')} год", title)]
    line = _period_line(report)
    if line:
        elems.append(paragraph(line, title))
    elems += [paragraph(company.get("name", ""), title), paragraph(f"Адрес приема населения: {company.get('reception_address','')}", normal), paragraph(f"ОГРН/ИНН: {company.get('ogrn_inn','')}", normal), paragraph(f"Лицо, уполномоченное давать разъяснения: {company.get('report_person','')}", normal), paragraph(str(company.get("report_contact", "")), normal), paragraph(_area_line(house), normal), paragraph(f"Дата размещения отчета: {format_date(report.get('publish_date')) or '________________'}", normal), Spacer(1, 4)]

    def add_table(headers, data, col_widths, intro):
        # The default Platypus frame adds 6 pt padding on both sides.
        available = doc.width - 12
        widths = _fit_pdf_columns(col_widths, available)
        header_rows, spans = _header_layout(headers)
        spans += _total_span(headers, data, len(header_rows))
        cells = [[paragraph(str(x).replace("информационно-телекоммуникационной",
                                          "информационно-\nтелекоммуникационной"), header)
                  for x in row] for row in header_rows]
        cells += [[paragraph(x) for x in row] for row in data]
        table = Table(cells, colWidths=widths, repeatRows=len(header_rows), splitInRow=1)
        table.setStyle(TableStyle([
            ("GRID", (0, 0), (-1, -1), 0.4, colors.black),
            ("BACKGROUND", (0, 0), (-1, len(header_rows)-1), colors.HexColor("#e9eef7")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("FONTNAME", (0, 0), (-1, -1), font_name),
            ("LEFTPADDING", (0, 0), (-1, len(header_rows)-1), 3),
            ("RIGHTPADDING", (0, 0), (-1, len(header_rows)-1), 3),
            *[("SPAN", (c1, r1), (c2, r2)) for r1, c1, r2, c2 in spans],
        ]))
        # Reserve room for the section introduction, repeated headers and at
        # least the first data row. Long tables remain splittable across pages.
        table.wrap(available, doc.height)
        required = sum(table._rowHeights[:len(header_rows)])
        # Reserve the start of a long first row, not a whole page for it.
        required += min(table._rowHeights[len(header_rows)], 36)
        required += sum(p.wrap(available, doc.height)[1] + p.getSpaceBefore() + p.getSpaceAfter()
                        for p in intro)
        elems.append(CondPageBreak(min(required, doc.height - 12)))
        elems.extend(intro)
        elems.extend([table, Spacer(1, 5)])

    add_table(CONTENT_HEADERS, _content_rows(bundle), [9*mm, 43*mm, 21*mm, 21*mm, 20*mm, 23*mm, 20*mm, 25*mm],
              [paragraph(CONTENT_HEADING, section)])

    repair_intro = [
        paragraph(REPAIR_HEADING, section),
        paragraph(f"Остаток (перерасход, сальдо) на 1 января отчетного периода: {balance_text(report.get('repair_start_balance'))}"),
        paragraph(_repair_accrual_line(report)),
        paragraph(f"Стоимость работ по текущему ремонту, выполненных за отчетный период: {money(report.get('repair_work_cost'))} руб."),
        paragraph(f"Остаток (перерасход, сальдо) на 31 декабря отчетного периода: {balance_text(report.get('repair_end_balance'))}"),
    ]
    add_table(REPAIR_HEADERS, _repair_rows(bundle), [10*mm, 48*mm, 34*mm, 24*mm, 28*mm, 42*mm], repair_intro)

    elems.extend([paragraph(MANAGEMENT_HEADING, standalone_section), paragraph(f"{money(_management_cost(bundle))} руб.")])

    add_table(CLAIMS_HEADERS, [_claims_row(bundle)], [12*mm, 50*mm, 74*mm, 50*mm],
              [paragraph(CLAIMS_HEADING, section)])

    add_table(FINANCIAL_HEADERS, _financial_table_rows(bundle), [10*mm, 62*mm, 30*mm, 28*mm, 28*mm, 28*mm],
              [paragraph(FINANCIAL_HEADING, section)])
    append_pdf(elems, bundle, paragraph)
    with _new_export_path(out_path) as target:
        doc.filename = str(target)
        doc.build(elems)
    return target
