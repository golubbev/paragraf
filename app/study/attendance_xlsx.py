from calendar import monthrange
from copy import copy
from io import BytesIO

from openpyxl import load_workbook
from openpyxl.styles import PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.pagebreak import Break

from app.core.settings import ROOT
from app.schedule.present import short_name

MONTHS = "январь февраль март апрель май июнь июль август сентябрь октябрь ноябрь декабрь".split()
FIRST_STUDENT_ROW = 5
STUDENTS_ON_ONE_PAGE = 31


def make_register(group, students, marks, day):
    book = load_workbook(ROOT / "assets/templates/attendance.xlsx")
    template = book.worksheets[0]
    sheet = book.create_sheet("Ведомость")
    days = monthrange(day.year, day.month)[1]
    total_col = days + 3
    last_col = total_col + 2
    total_row = FIRST_STUDENT_ROW + max(1, len(students))
    last_row = total_row + 2
    academic_year = day.year - (day.month < 9)

    # Reuse the template's report and signature styles, with a consistent grid for calendar days.
    template_columns = (1, 2, *([3] * days), 33, 34, 35)
    template_rows = (1, 2, 3, 4, 5, *([6] * (total_row - FIRST_STUDENT_ROW - 1)), 33, 34, 34)
    sheet.sheet_format = copy(template.sheet_format)
    for row, source_row in enumerate(template_rows, 1):
        if row < FIRST_STUDENT_ROW:
            sheet.row_dimensions[row].height = template.row_dimensions[source_row].height
        for col, source_col in enumerate(template_columns, 1):
            sheet.cell(row, col)._style = copy(template.cell(source_row, source_col)._style)

    for col in range(1, last_col + 1):
        width = 4 if col == 1 else 35 if col == 2 else 9 if col >= total_col else 3.2
        sheet.column_dimensions[get_column_letter(col)].width = width
    for first_row, first_col, end_row, end_col in [
        (1, 1, 1, last_col), (2, 1, 2, 2), (2, 3, 2, last_col), (3, total_col, 3, last_col),
        (total_row, total_col - 3, total_row, total_col - 1),
        (total_row + 1, 2, total_row + 1, last_col), (last_row, 2, last_row, last_col),
    ]:
        sheet.merge_cells(start_row=first_row, start_column=first_col, end_row=end_row, end_column=end_col)
    for col, label in enumerate(("№", "ФИО", *range(1, days + 1)), 1):
        sheet.merge_cells(start_row=3, start_column=col, end_row=4, end_column=col)
        sheet.cell(3, col, label)
    sheet["A2"] = "Группа " + short_name(group["name"])
    sheet["C2"] = f"Ведомость по учёту посещаемости за {MONTHS[day.month - 1]} {academic_year}–{academic_year + 1} учебный год"
    sheet.cell(3, total_col, "Пропуски")
    for col, label in enumerate(("Всего", "Уваж", "Неуваж"), total_col):
        sheet.cell(4, col, label)

    by_student = {}
    for mark in marks:
        if 1 <= mark["day"] <= days:
            by_student.setdefault(mark["student_id"], []).append(mark)
    totals = [0, 0, 0]
    for row, student in enumerate(students, FIRST_STUDENT_ROW):
        sheet.cell(row, 1, row - FIRST_STUDENT_ROW + 1)
        sheet.cell(row, 2, student["name"]).data_type = "s"
        hours = [0, 0, 0]
        for mark in by_student.get(student["id"], ()):
            status = mark["status"]
            cell = sheet.cell(row, 2 + mark["day"], "Н" if status == "yellow" else "н")
            if status in ("gray", "yellow"):
                cell.fill = PatternFill("solid", fgColor="FFBFBFBF" if status == "gray" else "FFFFFF00")
            hours[0] += mark["hours"]
            hours[2 if status == "white" else 1] += mark["hours"]
        for index, value in enumerate(hours):
            sheet.cell(row, total_col + index, value)
            totals[index] += value
    total_label = sheet.cell(total_row, total_col - 3, "Итого")
    total_label.alignment = copy(template["AD33"].alignment)
    for col, value in enumerate(totals, total_col):
        sheet.cell(total_row, col, value)

    elder_name = group.get("elder_name")
    if not elder_name and group.get("elder_id"):
        elder_name = next((student["name"] for student in students if student.get("telegram_id") == group["elder_id"]), None)
    blank = "___________________"
    sheet.cell(total_row + 1, 2, f"Староста (ФИО) {elder_name or blank}")
    sheet.cell(last_row, 2, f"Куратор (ФИО) {group.get('curator_name') or blank}")

    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 1 if len(students) <= STUDENTS_ON_ONE_PAGE else 0
    for offset in range(STUDENTS_ON_ONE_PAGE, len(students), STUDENTS_ON_ONE_PAGE):
        sheet.row_breaks.append(Break(id=FIRST_STUDENT_ROW + offset - 1))
    sheet.page_margins = copy(template.page_margins)
    sheet.print_title_rows = "1:4"
    sheet.print_area = f"A1:{get_column_letter(last_col)}{last_row}"
    for original in book.worksheets[:-1]:
        book.remove(original)
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()
