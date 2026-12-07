"""Employee Monthly Attendance Summary - per employee with summary + details."""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import cint, cstr, flt, getdate

from saudi_hr.saudi_hr.admin_api import _attendance_days

REPORT_NAME = "Employee Monthly Attendance Summary"


def execute(filters=None):
	filters = frappe._dict(filters or {})
	if not filters.get("employee"):
		frappe.throw(_("Employee is required / يرجى تحديد الموظف"))
	if not filters.get("from_date") or not filters.get("to_date"):
		frappe.throw(_("From Date and To Date are required / يرجى تحديد الفترة"))
	if getdate(filters.from_date) > getdate(filters.to_date):
		frappe.throw(_("From Date cannot be after To Date / تاريخ البداية لا يمكن أن يكون بعد تاريخ النهاية"))

	employee = filters.employee
	emp = frappe.db.get_value(
		"Employee",
		employee,
		["employee_name", "company", "department", "designation", "employee_number"],
		as_dict=True,
	) or {}

	if not filters.get("company") and emp.get("company"):
		filters.company = emp.get("company")
	if not filters.get("department") and emp.get("department"):
		filters.department = emp.get("department")

	views = _attendance_days(
		{"from_date": str(filters.from_date), "to_date": str(filters.to_date)},
		employee,
	)

	columns = get_columns()
	data = []
	summary = {
		"total_days": 0,
		"working_days": 0,
		"present": 0,
		"absent": 0,
		"on_leave": 0,
		"late_days": 0,
		"weekly_off_holiday": 0,
		"total_hours": 0.0,
		"late_minutes": 0,
		"overtime_hours": 0.0,
	}

	for view in views:
		key = view.get("status_key") or ""
		d = getdate(view.get("date"))
		day_name = d.strftime("%A")
		day_name_ar = {
			"Sunday": "الأحد",
			"Monday": "الاثنين",
			"Tuesday": "الثلاثاء",
			"Wednesday": "الأربعاء",
			"Thursday": "الخميس",
			"Friday": "الجمعة",
			"Saturday": "السبت",
		}.get(day_name, day_name)

		late_mins = cint(view.get("late_minutes") or 0)
		early_exit_mins = cint(view.get("early_exit_minutes") or 0)
		hours = flt(view.get("hours") or 0)
		overtime = flt(view.get("overtime_hours") or 0)
		if not overtime and hours and hours > 8:
			overtime = round(hours - 8, 2)

		status_label = view.get("status") or view.get("status_key") or ""
		reason = view.get("reason") or ""

		row = {
			"attendance_date": view.get("date"),
			"day": f"{day_name} / {day_name_ar}",
			"status": status_label,
			"day_type": view.get("day_type") or reason,
			"shift_type": view.get("shift_type") or "",
			"attendance_location": view.get("attendance_location") or "",
			"in_time": view.get("in_time") or "",
			"out_time": view.get("out_time") or "",
			"worked_hours": hours or 0,
			"late_minutes": late_mins or 0,
			"early_exit_minutes": early_exit_mins or 0,
			"overtime_hours": overtime or 0,
			"leave_type": reason if key == "on_leave" else "",
			"remarks": view.get("remarks") or reason or "",
			# not a column: lets the Excel export colour the day
			"status_key": key,
		}
		data.append(row)

		summary["total_days"] += 1
		if key in ("weekly_off", "holiday"):
			summary["weekly_off_holiday"] += 1
			continue
		if key == "on_leave":
			summary["on_leave"] += 1
			if hours:
				summary["total_hours"] += hours
			if overtime:
				summary["overtime_hours"] += overtime
			continue
		summary["working_days"] += 1
		if key in ("present", "in_progress"):
			summary["present"] += 1
			if late_mins > 0:
				summary["late_days"] += 1
		elif key == "missing" and not view.get("future"):
			summary["absent"] += 1
		elif late_mins > 0 and key not in ("weekly_off", "holiday"):
			summary["late_days"] += 1
		summary["total_hours"] += hours
		summary["late_minutes"] += late_mins
		summary["overtime_hours"] += overtime

	chart = None
	report_summary = [
		{"label": _("Employee / الموظف"), "value": f"{emp.get('employee_name') or employee} ({employee})", "indicator": "blue"},
		{"label": _("Company / الشركة"), "value": emp.get("company") or filters.get("company") or "-", "indicator": "blue"},
		{"label": _("Department / القسم"), "value": emp.get("department") or filters.get("department") or "-", "indicator": "blue"},
		{"label": _("Period / الفترة"), "value": f"{filters.from_date} - {filters.to_date}", "indicator": "blue"},
		{"label": _("Total Days / إجمالي الأيام"), "value": summary["total_days"], "indicator": "gray"},
		{"label": _("Working Days / أيام العمل"), "value": summary["working_days"], "indicator": "gray"},
		{"label": _("Present / الحضور"), "value": summary["present"], "indicator": "green"},
		{"label": _("Absent / الغياب"), "value": summary["absent"], "indicator": "red"},
		{"label": _("On Leave / في إجازة"), "value": summary["on_leave"], "indicator": "orange"},
		{"label": _("Late Days / أيام التأخر"), "value": summary["late_days"], "indicator": "orange"},
		{"label": _("Weekly Off / Holiday / عطلة أسبوعية/رسمية"), "value": summary["weekly_off_holiday"], "indicator": "gray"},
		{"label": _("Total Hours / إجمالي الساعات"), "value": round(flt(summary["total_hours"]), 2), "indicator": "blue"},
		{"label": _("Late Minutes / دقائق التأخر"), "value": summary["late_minutes"], "indicator": "orange"},
		{"label": _("Overtime Hours / ساعات إضافية"), "value": round(flt(summary["overtime_hours"]), 2), "indicator": "green"},
	]

	return columns, data, None, chart, report_summary


def get_columns():
	return [
		{"fieldname": "attendance_date", "label": _("Date / التاريخ"), "fieldtype": "Date", "width": 110},
		{"fieldname": "day", "label": _("Day / اليوم"), "fieldtype": "Data", "width": 140},
		{"fieldname": "status", "label": _("Status / الحالة"), "fieldtype": "Data", "width": 150},
		{"fieldname": "day_type", "label": _("Day Type / نوع اليوم"), "fieldtype": "Data", "width": 160},
		{"fieldname": "shift_type", "label": _("Shift / الوردية"), "fieldtype": "Link", "options": "Saudi Shift Type", "width": 130},
		{"fieldname": "attendance_location", "label": _("Location / الموقع"), "fieldtype": "Link", "options": "Attendance Location", "width": 150},
		{"fieldname": "in_time", "label": _("In Time / دخول"), "fieldtype": "Time", "width": 100},
		{"fieldname": "out_time", "label": _("Out Time / خروج"), "fieldtype": "Time", "width": 100},
		{"fieldname": "worked_hours", "label": _("Worked Hours / ساعات العمل"), "fieldtype": "Float", "width": 130},
		{"fieldname": "late_minutes", "label": _("Late Min / دقائق التأخر"), "fieldtype": "Int", "width": 120},
		{"fieldname": "early_exit_minutes", "label": _("Early Exit / الخروج المبكر"), "fieldtype": "Int", "width": 130},
		{"fieldname": "overtime_hours", "label": _("Overtime / إضافي"), "fieldtype": "Float", "width": 110},
		{"fieldname": "leave_type", "label": _("Leave Type / نوع الإجازة"), "fieldtype": "Data", "width": 160},
		{"fieldname": "remarks", "label": _("Remarks / ملاحظات"), "fieldtype": "Data", "width": 200},
	]


# ─── Excel export ─────────────────────────────────────────────────────────────

STATUS_KEY_LABELS = {"weekly_off": "عطلة أسبوعية", "holiday": "عطلة رسمية"}
# status_key -> (fill, font colour) for the day's row
STATUS_KEY_STYLES = {
	"missing": ("FDE2E1", "9B1C1C"),
	"absent": ("FDE2E1", "9B1C1C"),
	"on_leave": ("FEF3C7", "92400E"),
	"weekly_off": ("EEF0F3", "4B5563"),
	"holiday": ("EEF0F3", "4B5563"),
}
TOTAL_COLUMNS = ("worked_hours", "late_minutes", "early_exit_minutes", "overtime_hours")
INDICATOR_FILLS = {"blue": "DBEAFE", "green": "DCFCE7", "red": "FDE2E1", "orange": "FEF3C7", "gray": "EEF0F3"}


def _arabic(text):
	"""The Arabic half of a bilingual "English / عربي" label."""
	text = cstr(text)
	return text.rsplit(" / ", 1)[-1].strip() if " / " in text else text.strip()


@frappe.whitelist()
def download_excel(employee: str, from_date: str, to_date: str):
	"""The report as a formatted Excel workbook for one employee and period."""
	if not frappe.get_doc("Report", REPORT_NAME).is_permitted():
		frappe.throw(_("You are not allowed to view this report / ليس لديك صلاحية لعرض هذا التقرير"), frappe.PermissionError)
	filters = frappe._dict(employee=employee, from_date=from_date, to_date=to_date)
	columns, data, _message, _chart, summary = execute(filters)
	employee_name = frappe.db.get_value("Employee", employee, "employee_name") or employee

	frappe.response["filename"] = f"attendance-{employee}-{from_date}-{to_date}.xlsx"
	frappe.response["filecontent"] = build_excel(columns, data, summary, employee_name, filters).getvalue()
	frappe.response["type"] = "binary"


def build_excel(columns, data, summary, employee_name, filters):
	from io import BytesIO

	from openpyxl import Workbook
	from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
	from openpyxl.utils import get_column_letter

	book = Workbook()
	sheet = book.active
	sheet.title = "الحضور"
	sheet.sheet_view.rightToLeft = True
	sheet.sheet_view.showGridLines = False

	count = len(columns)
	last = get_column_letter(count)
	thin = Side(style="thin", color="C9CED6")
	border = Border(left=thin, right=thin, top=thin, bottom=thin)
	center = Alignment(horizontal="center", vertical="center", wrap_text=True)
	right = Alignment(horizontal="right", vertical="center", wrap_text=True)
	brand = "1F4E78"

	# title and period
	sheet.merge_cells(f"A1:{last}1")
	title = sheet["A1"]
	title.value = "تقرير الحضور الشهري للموظف"
	title.font = Font(bold=True, size=16, color="FFFFFF")
	title.fill = PatternFill("solid", fgColor=brand)
	title.alignment = center
	sheet.row_dimensions[1].height = 30
	sheet.merge_cells(f"A2:{last}2")
	sub = sheet["A2"]
	sub.value = f"{employee_name} ({filters.employee})   |   الفترة من {filters.from_date} إلى {filters.to_date}"
	sub.font = Font(bold=True, size=11, color=brand)
	sub.alignment = center
	sheet.row_dimensions[2].height = 22

	# summary cards: label over value, two cells wide each
	row = 4
	per_row = max(count // 2, 1)
	for index, item in enumerate(summary or []):
		line, slot = divmod(index, per_row)
		label_row = row + line * 2
		col = slot * 2 + 1
		fill = PatternFill("solid", fgColor=INDICATOR_FILLS.get(item.get("indicator"), "EEF0F3"))
		for r_offset, value, font in (
			(0, _arabic(item.get("label")), Font(size=9, color="4B5563")),
			(1, item.get("value"), Font(bold=True, size=12, color="111827")),
		):
			sheet.merge_cells(start_row=label_row + r_offset, start_column=col, end_row=label_row + r_offset, end_column=col + 1)
			cell = sheet.cell(row=label_row + r_offset, column=col, value=value)
			cell.font = font
			cell.alignment = center
			sheet.row_dimensions[label_row + r_offset].height = 16 if r_offset == 0 else 24
			for c in (col, col + 1):
				target = sheet.cell(row=label_row + r_offset, column=c)
				target.fill = fill
				target.border = border
	lines = -(-len(summary or []) // per_row)
	header_row = row + lines * 2 + 1

	# the day table
	for index, column in enumerate(columns, start=1):
		cell = sheet.cell(row=header_row, column=index, value=_arabic(column.get("label")))
		cell.font = Font(bold=True, color="FFFFFF")
		cell.fill = PatternFill("solid", fgColor=brand)
		cell.alignment = center
		cell.border = border
		sheet.column_dimensions[get_column_letter(index)].width = max(12, min(32, cint(column.get("width") or 100) // 7))
	sheet.row_dimensions[header_row].height = 28

	stripe = PatternFill("solid", fgColor="F7F9FC")
	totals = {key: 0.0 for key in TOTAL_COLUMNS}
	for offset, record in enumerate(data):
		r = header_row + 1 + offset
		key = record.get("status_key") or ""
		style = STATUS_KEY_STYLES.get(key)
		fill = PatternFill("solid", fgColor=style[0]) if style else (stripe if offset % 2 else None)
		for index, column in enumerate(columns, start=1):
			fieldname = column["fieldname"]
			value = record.get(fieldname)
			fieldtype = column.get("fieldtype")
			if fieldname == "status":
				value = STATUS_KEY_LABELS.get(cstr(value), _arabic(value))
			elif fieldname in ("day", "day_type", "leave_type", "remarks"):
				value = _arabic(value)
			elif fieldtype == "Date" and value:
				value = getdate(value)
			elif fieldtype in ("Float", "Int"):
				value = flt(value, 2) if fieldtype == "Float" else cint(value)
				if fieldname in totals:
					totals[fieldname] += flt(value)
				if not value:
					value = None
			cell = sheet.cell(row=r, column=index, value=value if value != "" else None)
			cell.border = border
			cell.alignment = right if fieldtype in ("Data", "Link") else center
			if fieldtype == "Date":
				cell.number_format = "yyyy-mm-dd"
			elif fieldtype == "Float":
				cell.number_format = "0.00"
			if fill:
				cell.fill = fill
			if style:
				cell.font = Font(color=style[1])
			if fieldname in ("late_minutes", "early_exit_minutes") and value:
				cell.font = Font(bold=True, color="B45309")

	# totals
	total_row = header_row + 1 + len(data)
	total_fill = PatternFill("solid", fgColor="E5ECF6")
	for index, column in enumerate(columns, start=1):
		fieldname = column["fieldname"]
		value = None
		if index == 1:
			value = "الإجمالي"
		elif fieldname in totals:
			value = round(totals[fieldname], 2)
		cell = sheet.cell(row=total_row, column=index, value=value)
		cell.font = Font(bold=True, color=brand)
		cell.fill = total_fill
		cell.border = border
		cell.alignment = center
		if column.get("fieldtype") == "Float":
			cell.number_format = "0.00"

	sheet.freeze_panes = sheet.cell(row=header_row + 1, column=1)
	if data:
		sheet.auto_filter.ref = f"A{header_row}:{last}{header_row + len(data)}"
	sheet.print_title_rows = f"{header_row}:{header_row}"
	sheet.page_setup.orientation = "landscape"
	sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
	sheet.page_setup.fitToWidth = 1
	sheet.page_setup.fitToHeight = 0
	sheet.sheet_properties.pageSetUpPr.fitToPage = True
	sheet.print_options.horizontalCentered = True
	sheet.page_margins.left = sheet.page_margins.right = 0.3

	output = BytesIO()
	book.save(output)
	output.seek(0)
	return output
