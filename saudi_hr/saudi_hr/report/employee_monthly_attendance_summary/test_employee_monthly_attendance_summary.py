from io import BytesIO

import frappe
from frappe.tests.utils import FrappeTestCase
from openpyxl import load_workbook

from saudi_hr.saudi_hr.report.employee_monthly_attendance_summary import (
	employee_monthly_attendance_summary as report,
)

COLUMNS = report.get_columns()


def _day(date, status_key, status, **values):
	row = {column["fieldname"]: "" for column in COLUMNS}
	row.update(attendance_date=date, status_key=status_key, status=status, day="Sunday / الأحد")
	row.update(values)
	return row


class TestAttendanceExcel(FrappeTestCase):
	def _sheet(self, data, summary=None):
		filters = frappe._dict(employee="EMP-1", from_date="2026-11-01", to_date="2026-11-30")
		output = report.build_excel(COLUMNS, data, summary or [], "Test Employee", filters)
		return load_workbook(BytesIO(output.getvalue())).active

	def _header_row(self, sheet):
		for row in sheet.iter_rows(min_col=1, max_col=1):
			if row[0].value == "التاريخ":
				return row[0].row
		self.fail("no header row")

	def test_headers_and_values_are_arabic_and_totalled(self):
		sheet = self._sheet(
			[
				_day("2026-11-01", "present", "Present / حاضر", worked_hours=8.5, late_minutes=10),
				_day("2026-11-02", "present", "Present / حاضر", worked_hours=7.25, late_minutes=5),
				_day("2026-11-03", "weekly_off", "weekly_off"),
			],
			[{"label": "Present / الحضور", "value": 2, "indicator": "green"}],
		)
		header = self._header_row(sheet)
		labels = [cell.value for cell in sheet[header]]
		self.assertEqual(labels[0], "التاريخ")
		self.assertIn("دقائق التأخر", labels)
		self.assertEqual(sheet.cell(row=header + 1, column=2).value, "الأحد")
		self.assertEqual(sheet.cell(row=header + 1, column=3).value, "حاضر")
		self.assertEqual(sheet.cell(row=header + 3, column=3).value, "عطلة أسبوعية")

		total = [cell.value for cell in sheet[header + 4]]
		self.assertEqual(total[0], "الإجمالي")
		self.assertEqual(total[labels.index("ساعات العمل")], 15.75)
		self.assertEqual(total[labels.index("دقائق التأخر")], 15)
		self.assertEqual(sheet.freeze_panes, f"A{header + 1}")
		self.assertTrue(sheet.sheet_view.rightToLeft)

	def test_absent_and_leave_days_are_coloured(self):
		sheet = self._sheet(
			[
				_day("2026-11-01", "missing", "Absent / غائب"),
				_day("2026-11-02", "on_leave", "Sick Leave / إجازة مرضية"),
			]
		)
		header = self._header_row(sheet)
		self.assertEqual(sheet.cell(row=header + 1, column=1).fill.fgColor.rgb[-6:], "FDE2E1")
		self.assertEqual(sheet.cell(row=header + 2, column=1).fill.fgColor.rgb[-6:], "FEF3C7")

	def test_download_requires_report_permission(self):
		frappe.set_user("Guest")
		try:
			with self.assertRaises(frappe.PermissionError):
				report.download_excel("EMP-1", "2026-11-01", "2026-11-30")
		finally:
			frappe.set_user("Administrator")
