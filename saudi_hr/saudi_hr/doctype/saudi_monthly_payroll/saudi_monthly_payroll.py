from io import BytesIO
from os.path import splitext
from pathlib import Path

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, cint, cstr, flt, get_datetime, getdate, today
from frappe.utils.file_manager import save_file
from frappe.utils.xlsxutils import make_xlsx
from openpyxl import Workbook, load_workbook
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.styles import Alignment, Font, PatternFill

from saudi_hr.saudi_hr.doctype.employee_loan.employee_loan import apply_payroll_loan_deductions, get_due_loan_deduction, revert_payroll_loan_deductions
from saudi_hr.saudi_hr.utils import assert_doctype_permissions, assert_positive_basic_salary, calculate_prorated_sick_leave_deduction, get_contract_nationality_lookup, get_employee_gosi_nationality, get_employee_salary_components, get_gosi_base, get_gosi_rates, get_overlap_days, is_gosi_company_paid, parse_penalty_to_days, round_gosi_amount, text_matches_tokens

GOSI_MAX_BASE = 45000.0
PREFERRED_SOURCE_WORKBOOK_SHEETS = ("مسير الرواتب", "كشف الرواتب طباعة", "كشف الرواتب", "كشف المصدر")
MAX_WORKBOOK_FILE_SIZE_BYTES = 10 * 1024 * 1024
ALLOWED_WORKBOOK_EXTENSIONS = {".xlsx", ".xlsm", ".xls"}
EMPLOYEE_SETUP_TEMPLATE_HEADERS = [
	"source_row",
	"payroll_employee_id",
	"payroll_employee_name",
	"national_id",
	"company",
	"department",
	"designation",
	"employee_number",
	"first_name",
	"middle_name",
	"last_name",
	"gender",
	"date_of_birth",
	"date_of_joining",
	"status",
	"remarks",
]
PAYROLL_IMPORT_TEMPLATE_HEADERS = [
	"الرقم الوظيفي",
	"الاسم",
	"مركز التكلفة",
	"مكان العمل",
	"الوظيفة",
	"بنك / كاش",
	"الاساسي",
	"بدل السكن",
	"بدل المواصلات",
	"بدلات اخرى",
	"الإضافي",
	"الاجمالي",
	"ايام العمل",
	"ايام الغياب",
	"خصم الغياب",
	"ساعات التأخير",
	"خصم التأخير",
	"خصم الجزاءات",
	"خصم التأمينات",
	"خصم السلف والاستقطاعات",
	"خصومات أخرى",
	"إجمالي الخصومات",
	"صافي الراتب",
	"رقم الهوية",
	"التأمينات",
	"حالة التحقق",
]

WORKBOOK_HEADER_ALIASES = {
	"employee_id": {"الرقم الوظيفي"},
	"employee_name": {"الاسم", "الإسم"},
	"designation": {"الوظيفة"},
	"work_location": {"مكان العمل"},
	"department": {"الإدارة"},
	"cost_center": {"مركز التكلفة", "مركز تكلفة", "cost center", "cost centre"},
	"salary_mode": {"بنك كاش", "بنك / كاش", "بنك/كاش"},
	"basic_salary": {"الاساسي"},
	"housing_allowance": {"بدل السكن"},
	"transport_allowance": {"بدل المواصلات"},
	"other_allowances": {"بدلات اخرى"},
	"gross_salary": {"الاجمالي", "اجمالي البدلات", "إجمالي البدلات"},
	"working_days": {"ايام العمل"},
	"absence_days": {"ايام الغياب", "عدد أيام الغياب"},
	"absence_value": {"قيمة ايام الغياب", "خصم الغياب"},
	"late_hours": {"ساعات التأخير"},
	"late_value": {"قيمة التأخير", "خصم التأخير"},
	"gosi_deduction": {"خصم التأمينات"},
	"additions": {"إضافات", "الإضافي", "اضافي", "إضافي"},
	"penalty_deduction": {"خصم الجزاءات", "خصم الجزاء"},
	"advance_deduction": {
		"خصم السلف",
		"خصم السلف والاستقطاعات",
		"خصم السلف والإستقطاعات",
	},
	"manual_deduction": {"خصم", "خصومات أخرى", "خصومات اخرى"},
	"total_deductions": {"اجمالي الخصم", "إجمالي الخصم", "إجمالي الخصومات", "اجمالي الخصومات"},
	"net_salary": {"صافى الراتب", "صافي الراتب"},
	"national_id": {"رقم الهوية"},
	"gosi_registration": {"التأمينات", "رقم اشتراك التأمينات"},
}

# أعمدة ملف الحوالات البنكية بالترتيب المعتمد من البنك (من اليمين إلى اليسار).
BANK_TRANSFER_SHEET_HEADERS = [
	"البنك",
	"رقم الحساب",
	"اجمالي الراتب",
	"ملاحظات",
	"اسم الموظف",
	"رقم الهوية او الاقامة",
	"عنوان الموظف",
	"الراتب الاساسي",
	"بدل سكن",
	"بدلات اخرى",
	"خصومات",
]

# كشف تفصيل الرواتب والخصومات: (العنوان، الحقل أو المفتاح، رقمي؟)
PAYROLL_DETAIL_SHEET_COLUMNS = [
	("م", "_index", False),
	("الرقم الوظيفي", "payroll_employee_id", False),
	("اسم الموظف", "employee_name", False),
	("القسم", "_department", False),
	("المسمى الوظيفي", "designation", False),
	("الراتب الأساسي", "basic_salary", True),
	("بدل سكن", "housing_allowance", True),
	("بدل مواصلات", "transport_allowance", True),
	("بدلات أخرى", "other_allowances", True),
	("إجمالي الراتب", "gross_salary", True),
	("العمل الإضافي", "overtime_addition", True),
	("إضافات أخرى", "_adjustment_additions", True),
	("أيام الغياب", "absence_days", True),
	("خصم التأمينات", "gosi_employee_deduction", True),
	("خصم الإجازة المرضية", "sick_leave_deduction", True),
	("خصم القرض", "loan_deduction", True),
	("خصم الغياب", "absence_deduction", True),
	("خصم التأخير والانصراف المبكر", "late_deduction", True),
	("خصم الجزاءات", "penalty_deduction", True),
	("خصم المخالفات", "violation_deduction", True),
	("خصم السلف", "advance_deduction", True),
	("خصومات أخرى", "other_deductions", True),
	("تعديلات خصم", "_adjustment_deductions", True),
	("إجمالي الخصومات", "total_deductions", True),
	("صافي الراتب", "net_salary", True),
	("ملاحظات الحضور", "attendance_flags", False),
]


def _required_workbook_field_labels() -> dict[str, str]:
	return {
		"employee_id": _("Payroll ID / الرقم الوظيفي"),
		"employee_name": _("Name / الاسم"),
		"basic_salary": _("Basic / الأساسي"),
		"gross_salary": _("Gross / الإجمالي"),
		"total_deductions": _("Total Deductions / إجمالي الخصومات"),
		"net_salary": _("Net / الصافي"),
	}


class SaudiMonthlyPayroll(Document):

	def validate(self):
		self.period_label = f"{self.month} {self.year}"
		if not self.status:
			self.status = "Draft / مسودة"
		self._validate_no_duplicate_payroll()
		self._validate_no_duplicate_employee_rows()
		self._recalculate_employee_rows()
		self._validate_non_negative_net_salary()
		self._recalculate_totals()

	def _validate_no_duplicate_employee_rows(self):
		seen = set()
		for row in (self.employees or []):
			if not row.employee:
				continue
			if row.employee in seen:
				frappe.throw(_("Duplicate employee {0} in payroll rows").format(row.employee))
			seen.add(row.employee)

	def _validate_no_duplicate_payroll(self):
		filters = {"company": self.company, "docstatus": 1, "name": ["!=", self.name]}
		if self.month and self.year:
			existing = frappe.get_all("Saudi Monthly Payroll", filters=filters, fields=["name", "month", "year", "period_from", "period_to"])
			for ex in existing:
				if ex.get("month") == self.month and ex.get("year") == self.year:
					frappe.throw(_("A submitted payroll already exists for {0} {1}: {2}").format(self.month, self.year, ex.name))
				pf, pt = self.period_from, self.period_to
				ef, et = ex.get("period_from"), ex.get("period_to")
				if pf and pt and ef and et:
					if getdate(pf) <= getdate(et) and getdate(ef) <= getdate(pt):
						frappe.throw(_("Payroll period overlaps with submitted payroll: {0}").format(ex.name))

	def _validate_non_negative_net_salary(self):
		for row in self.employees:
			if flt(row.net_salary) < 0:
				employee_label = row.employee_name or row.employee or _("Unknown Employee")
				frappe.throw(
					_(
						"Net salary for {0} cannot be negative. Please review loan, sick leave, and other deductions.<br>"
						"لا يمكن أن يكون صافي الراتب للموظف {0} سالباً. يرجى مراجعة خصومات القرض والإجازات والخصومات الأخرى."
					).format(employee_label),
					title=_("Negative Net Salary / صافي راتب سالب"),
				)

	def _recalculate_employee_rows(self):
		adjustments_by_employee = {}
		for item in getattr(self, "adjustment_items", []) or []:
			employee = getattr(item, "employee", None)
			if not employee:
				continue
			bucket = adjustments_by_employee.setdefault(employee, {"additions": 0.0, "deductions": 0.0})
			amt = flt(item.amount)
			if "Addition" in (item.item_type or "") or "إضافة" in (item.item_type or ""):
				bucket["additions"] += amt
			else:
				bucket["deductions"] += amt

		for row in self.employees:
			gross = round(
				flt(row.basic_salary)
				+ flt(row.housing_allowance)
				+ flt(row.transport_allowance)
				+ flt(row.other_allowances),
				2,
			)
			total_deductions = round(
				flt(row.gosi_employee_deduction)
				+ flt(row.sick_leave_deduction)
				+ flt(row.loan_deduction)
				+ flt(getattr(row, "absence_deduction", 0.0))
				+ flt(getattr(row, "late_deduction", 0.0))
				+ flt(getattr(row, "penalty_deduction", 0.0))
				+ flt(getattr(row, "violation_deduction", 0.0))
				+ flt(getattr(row, "advance_deduction", 0.0))
				+ flt(getattr(row, "other_deductions", 0.0)),
				2,
			)

			adj = adjustments_by_employee.get(row.employee or "", {"additions": 0.0, "deductions": 0.0})
			adj_additions = flt(adj.get("additions"))
			adj_deductions = flt(adj.get("deductions"))

			total_deductions = round(total_deductions + adj_deductions, 2)

			row.gross_salary = gross
			row.total_deductions = total_deductions
			row.net_salary = round(gross + flt(row.overtime_addition) + adj_additions - total_deductions, 2)
			row.cost_center = _resolve_cost_center_link(getattr(row, "cost_center", None), self.company) or getattr(row, "cost_center", None)

	def _recalculate_totals(self):
		"""إعادة حساب الإجماليات من الجدول الفرعي."""
		self.total_employees = len(self.employees)
		self.total_gross = round(sum(flt(r.gross_salary) for r in self.employees), 2)
		self.total_gosi_deductions = round(sum(flt(r.gosi_employee_deduction) for r in self.employees), 2)
		self.total_gosi_company_paid = round(
			sum(flt(getattr(r, "gosi_company_paid_amount", 0.0)) for r in self.employees), 2
		)
		self.total_sick_deductions = round(sum(flt(r.sick_leave_deduction) for r in self.employees), 2)
		self.total_loan_deductions = round(sum(flt(r.loan_deduction) for r in self.employees), 2)
		adjustment_deductions = 0.0
		for item in getattr(self, "adjustment_items", []) or []:
			if "Addition" not in (item.item_type or "") and "إضافة" not in (item.item_type or ""):
				adjustment_deductions += flt(item.amount)
		self.total_other_deductions = round(
			sum(
				flt(getattr(r, "absence_deduction", 0.0))
				+ flt(getattr(r, "late_deduction", 0.0))
				+ flt(getattr(r, "penalty_deduction", 0.0))
				+ flt(getattr(r, "violation_deduction", 0.0))
				+ flt(getattr(r, "advance_deduction", 0.0))
				+ flt(getattr(r, "other_deductions", 0.0))
				for r in self.employees
			)
			+ adjustment_deductions,
			2,
		)
		self.total_overtime = round(sum(flt(r.overtime_addition) for r in self.employees), 2)
		self.total_net_payable = round(sum(flt(r.net_salary) for r in self.employees), 2)

	def on_submit(self):
		self._validate_no_duplicate_payroll()
		apply_payroll_loan_deductions(self)
		self.db_set("status", "Completed / مكتمل")

	def on_cancel(self):
		revert_payroll_loan_deductions(self)
		self.db_set("status", "Cancelled / ملغى")


# ─── Whitelist API Methods ───────────────────────────────────────────────────────

@frappe.whitelist(methods=["POST"])
def fetch_employees(doc_name: str):
	"""
	جلب جميع الموظفين النشطين للشركة وملء الجدول الفرعي.
	يُستدعى من زر JavaScript.
	"""
	doc = frappe.get_doc("Saudi Monthly Payroll", doc_name)
	frappe.has_permission("Saudi Monthly Payroll", "write", doc=doc, throw=True)
	if getattr(doc, "source_workbook", None):
		frappe.throw(
			_(
				"A payroll workbook is attached. Import the workbook so its overtime and deductions are preserved; "
				"Fetch Employees uses contract data only. Detach the workbook first if contract-based payroll is intentional.<br>"
				"يوجد ملف رواتب مرفق. استخدم استيراد ملف الرواتب حتى تُحفظ قيم الإضافي والخصومات الموجودة فيه؛ "
				"جلب الموظفين يعتمد على بيانات العقود فقط. احذف المرفق أولاً إذا كنت تقصد إنشاء المسير من العقود."
			),
			title=_("Workbook Import Required / يلزم استيراد ملف الرواتب"),
		)

	employees = frappe.get_all(
		"Employee",
		filters={"company": doc.company, "status": "Active"},
		fields=_get_employee_fetch_fields(),
		order_by="employee_name",
	)

	if not employees:
		doc.set("employees", [])
		doc._recalculate_totals()
		doc.save()
		return {"count": 0, "total_net": 0.0}

	emp_names = [e["name"] for e in employees]
	period = _resolve_attendance_period(doc)
	employment = _employment_dates(emp_names)

	# ── جلب بدلات العقود ورواتبها دفعةً واحدة ───────────────────────────────
	contract_rows = frappe.db.sql(
		"""SELECT employee, basic_salary, housing_allowance, transport_allowance, other_allowances, total_salary
		   FROM `tabSaudi Employment Contract`
		   WHERE employee IN %(names)s
		     AND contract_status = 'Active / نشط'
		     AND docstatus = 1
		   ORDER BY start_date DESC""",
		{"names": emp_names},
		as_dict=True,
	)
	contract_map = {}
	for row in contract_rows:
		if row["employee"] not in contract_map:
			contract_map[row["employee"]] = row

	# ── حساب نطاق الشهر مرة واحدة ──────────────────────────────────────────
	import calendar as _cal
	month_num = _month_name_to_num(doc.month)
	month_start = f"{doc.year}-{month_num:02d}-01"
	last_day = _cal.monthrange(int(doc.year), month_num)[1]
	month_end = f"{doc.year}-{month_num:02d}-{last_day:02d}"

	# ── جلب الإجازات المرضية دفعةً واحدة ───────────────────────────────────
	sick_rows = frappe.db.sql(
		"""SELECT employee, leave_pay_amount, total_days, daily_salary, from_date, to_date
		   FROM `tabSaudi Sick Leave`
		   WHERE employee IN %(names)s AND docstatus=1
		     AND from_date <= %(end)s AND to_date >= %(start)s""",
		{"names": emp_names, "start": month_start, "end": month_end},
		as_dict=True,
	)
	sick_map: dict = {}
	for sr in sick_rows:
		sick_map.setdefault(sr["employee"], []).append(sr)

	# ── جلب العمل الإضافي المعتمد دفعةً واحدة ───────────────────────────────
	ot_rows = frappe.db.sql(
		"""SELECT employee, overtime_amount, approval_status
		   FROM `tabOvertime Request`
		   WHERE employee IN %(names)s AND docstatus=1
		     AND date BETWEEN %(start)s AND %(end)s""",
		{"names": emp_names, "start": month_start, "end": month_end},
		as_dict=True,
	)
	ot_map: dict = {}
	for ot in ot_rows:
		if not text_matches_tokens(ot.get("approval_status"), "approved", "موافق"):
			continue
		ot_map[ot["employee"]] = ot_map.get(ot["employee"], 0.0) + flt(ot["overtime_amount"])

	loan_map = {emp_name: get_due_loan_deduction(emp_name, month_num, int(doc.year)) for emp_name in emp_names}

	# الجنسية مصدرها عقد العمل السعودي عندما لا يحمل سجل الموظف حقل الجنسية،
	# وبدونها تُحتسب نسبة غير السعوديين خطأً على السعوديين.
	nationality_map = get_contract_nationality_lookup(emp_names)

	# مسح الجدول الحالي
	warnings = []
	attendance_reset_names = _attendance_generated_employee_labels(doc)
	if attendance_reset_names:
		warnings.append(_get_attendance_reset_warning(attendance_reset_names))

	doc.set("employees", [])
	skipped_employees = []

	for emp in employees:
		dates = employment.get(emp["name"], {})
		payable_days = _payable_days(dates.get("date_of_joining"), dates.get("relieving_date"), period)
		if payable_days == 0:
			warnings.append(_get_outside_period_warning(emp.get("employee_name") or emp["name"], dates, period))
			continue
		contract = contract_map.get(emp["name"])
		basic = flt(contract["basic_salary"]) if contract else 0.0
		if not basic:
			basic = get_employee_salary_components(emp["name"])["basic_salary"]
		if flt(basic) <= 0:
			employee_label = emp.get("employee_name") or emp["name"]
			warnings.append(_get_zero_basic_salary_skip_warning(employee_label))
			skipped_employees.append(employee_label)
			continue
		housing = flt(contract["housing_allowance"]) if contract else 0.0
		transport = flt(contract["transport_allowance"]) if contract else 0.0
		other = flt(contract["other_allowances"]) if contract else 0.0
		# GOSI (capped on the monthly wage, then cut to the payable days) and
		# sick leave are reckoned from the full monthly wage.
		full_basic = basic
		full_components = (basic, housing, transport, other)
		if payable_days:
			basic, housing, transport, other = (_prorate(value, payable_days) for value in full_components)
		gross = round(basic + housing + transport + other, 2)

		nationality = _resolve_employee_nationality(emp, nationality_map)
		if not nationality:
			warnings.append(_get_unknown_nationality_warning(emp.get("employee_name") or emp["name"]))
		gosi = _calculate_employee_gosi(emp["name"], nationality, *full_components, month_start, payable_days)
		gosi_deduction = gosi["deduction"]
		gosi_company_paid = gosi["company_paid"]
		gosi_company_paid_amount = gosi["company_paid_amount"]

		sick_deduction = calculate_prorated_sick_leave_deduction(
			sick_map.get(emp["name"], []),
			month_start,
			month_end,
			round(full_basic / 30, 2),
		)

		overtime = round(ot_map.get(emp["name"], 0.0), 2)
		loan_info = loan_map.get(emp["name"], {"loan_deduction": 0.0, "installment_names": []})
		loan_deduction = round(flt(loan_info.get("loan_deduction")), 2)
		total_deductions = round(gosi_deduction + sick_deduction + loan_deduction, 2)
		net = round(gross + overtime - total_deductions, 2)

		doc.append("employees", {
			"employee": emp["name"],
			"employee_name": emp.get("employee_name", ""),
			"department": emp.get("department", ""),
			"nationality": nationality,
			"payroll_employee_id": _employee_number(emp),
			"work_location": "",
			"designation": emp.get("designation") or "",
			"salary_mode": "",
			"gosi_registration": "",
			"payable_days": payable_days,
			"attendance_flags": _payable_days_flag(payable_days, dates, full_components),
			"working_days": 0.0,
			"absence_days": 0.0,
			"late_hours": 0.0,
			"basic_salary": basic,
			"housing_allowance": housing,
			"transport_allowance": transport,
			"other_allowances": other,
			"gross_salary": gross,
			"gosi_employee_deduction": gosi_deduction,
			"gosi_company_paid": gosi_company_paid,
			"gosi_company_paid_amount": gosi_company_paid_amount,
			"sick_leave_deduction": round(sick_deduction, 2),
			"loan_deduction": loan_deduction,
			"total_deductions": total_deductions,
			"overtime_addition": overtime,
			"loan_installments": ", ".join(loan_info.get("installment_names", [])),
			"net_salary": net,
				"cost_center": _get_company_default_cost_center(emp.get("company") or ""),
		})

	doc._recalculate_totals()
	doc.save()
	if skipped_employees:
		sample_names = ", ".join(skipped_employees[:5])
		extra_count = max(len(skipped_employees) - 5, 0)
		extra_text = _(" (+{0} more)").format(extra_count) if extra_count else ""
		_add_payroll_audit_comment(
			doc,
			_(
				"Fetched payroll rows for {0} employees and skipped {1} because their basic salary is zero: {2}{3}."
			).format(len(doc.employees), len(skipped_employees), sample_names, extra_text),
		)
	return {
		"count": len(doc.employees),
		"source_count": len(employees),
		"skipped_count": len(skipped_employees),
		"warnings": warnings,
		"total_net": doc.total_net_payable,
	}


# ─── Attendance → Payroll Deductions ────────────────────────────────────────────

APPROVED_ABSENCE_CASE_STATUS = "Closed / مغلق"
DISCIPLINARY_APPROVED_STATUSES = ("Decision Issued / صدر القرار", "Closed / مغلقة")
PENALTY_MONTHLY_CAP_DAYS = 5.0
DEFAULT_WORKING_HOURS_PER_DAY = 8.0
DEFAULT_PERIOD_CUTOFF_DAY = 21

# Unexcused absence penalties, MHRSD violations table (attendance items 11-16).
# A run of consecutive absent days is one violation; its length picks the item
# and its repeat count inside the contract year picks the column.
UNEXCUSED_ABSENCE_TYPES = ("Unauthorised Absence / غياب بدون إذن", "No Call No Show / غياب بدون إشعار")
ABSENCE_VIOLATION_BANDS = ((1, 1, "ATT-011"), (2, 6, "ATT-012"), (7, 10, "ATT-013"), (11, 15, "ATT-014"))
ABSENCE_TERMINATION_CODE = "ATT-015"
ABSENCE_INTERMITTENT_LIMIT_DAYS = 30
ABSENCE_VIOLATION_FALLBACK = {
	"ATT-011": ("50% daily wage", "One day / يوم", "Two days / يومان", "Three days / ثلاثة أيام"),
	"ATT-012": ("Two days / يومان", "Three days / ثلاثة أيام", "Four days / أربعة أيام", "Promotion delay or one allowance denial"),
	"ATT-013": ("Four days / أربعة أيام", "Five days / خمسة أيام", "Promotion delay or one allowance denial", "Termination with EOSB"),
	"ATT-014": ("Five days / خمسة أيام", "Promotion delay or one allowance denial with termination warning", "Termination under Article 80", ""),
}
SINGLE_VIOLATION_CAP_DAYS = 5.0



@frappe.whitelist(methods=["POST"])
def preview_attendance_deductions(doc_name: str):
	"""Read-only preview of what Generate Attendance & Deductions would write."""
	doc = frappe.get_doc("Saudi Monthly Payroll", doc_name)
	frappe.has_permission("Saudi Monthly Payroll", "write", doc=doc, throw=True)
	period = _resolve_attendance_period(doc)
	rows = _build_attendance_deductions(doc, period)
	return {
		"period_from": str(period["from"]),
		"period_to": str(period["to"]),
		"rows": rows,
	}


@frappe.whitelist(methods=["POST"])
def apply_attendance_deductions(doc_name: str):
	"""Write attendance-derived deductions onto the payroll rows.

	Only absence covered by a closed Absence Case, and fines on an approved
	Disciplinary Procedure, become money.  Everything else is recorded as a
	flag so a human decides.  The document is saved (never submitted), so loans,
	WPS and the posting date keep behaving exactly as before.
	"""
	doc = frappe.get_doc("Saudi Monthly Payroll", doc_name)
	frappe.has_permission("Saudi Monthly Payroll", "write", doc=doc, throw=True)
	if doc.docstatus != 0:
		frappe.throw(
			_("Attendance deductions can only be generated on a draft payroll.<br>يمكن احتساب خصومات الحضور على مسودة مسير الرواتب فقط.")
		)

	period = _resolve_attendance_period(doc)
	rows = _build_attendance_deductions(doc, period)
	by_employee = {row["employee"]: row for row in rows}
	changed = 0
	for row in doc.employees:
		result = by_employee.get(row.employee)
		if not result:
			continue
		row.working_days = result["working_days"]
		row.absence_days = result["absence_days"]
		row.late_hours = result["late_hours"]
		row.absence_deduction = result["absence_deduction"]
		row.late_deduction = result["late_deduction"]
		row.penalty_deduction = result["penalty_deduction"]
		row.violation_deduction = flt(result.get("violation_deduction"))
		row.attendance_flags = result["flags"]
		changed += 1

	doc.period_from = period["from"]
	doc.period_to = period["to"]
	doc._recalculate_employee_rows()
	doc._recalculate_totals()
	doc.save()
	_add_payroll_audit_comment(
		doc,
		_("Generated attendance deductions for {0} employees for the period {1} to {2}.").format(
			changed, period["from"], period["to"]
		),
	)
	return {
		"count": changed,
		"period_from": str(period["from"]),
		"period_to": str(period["to"]),
		"rows": rows,
	}


@frappe.whitelist(methods=["POST"])
def recalculate_payroll_lateness(doc_name: str):
	"""Re-measure the period's attendance against each employee's current shift.

	Lateness is stamped when a day is punched.  When HR fixes a shift
	afterwards (say an open shift replaced by a flexible 8-4), the days
	already recorded keep the old figures until this runs.  It only touches
	attendance; press Generate Attendance & Deductions afterwards.
	"""
	from saudi_hr.saudi_hr.attendance_policy import recompute_attendance_variance

	doc = frappe.get_doc("Saudi Monthly Payroll", doc_name)
	frappe.has_permission("Saudi Monthly Payroll", "write", doc=doc, throw=True)
	frappe.has_permission("Saudi Daily Attendance", "write", throw=True)
	if doc.docstatus != 0:
		frappe.throw(
			_("Lateness can only be recalculated on a draft payroll.<br>يمكن إعادة احتساب التأخير على مسودة مسير الرواتب فقط.")
		)
	period = _resolve_attendance_period(doc)
	days = employees = 0
	for row in doc.employees:
		if not row.employee:
			continue
		changed = recompute_attendance_variance(row.employee, period["from"], period["to"])
		days += changed
		employees += 1 if changed else 0
	_add_payroll_audit_comment(
		doc,
		_("Recalculated lateness against current shifts for {0} to {1}: {2} day(s) of {3} employee(s) changed.").format(
			period["from"], period["to"], days, employees
		),
	)
	return {"days": days, "employees": employees, "period_from": str(period["from"]), "period_to": str(period["to"])}


@frappe.whitelist(methods=["POST"])
def bulk_register_payroll_absences(doc_name: str, absence_type=None, note=None):
	"""Register every unregistered absent/missing day in the payroll window.

	Creates one single-day closed Absence Case per day, exactly like the
	per-day panel button, so the next Generate Attendance & Deductions deducts
	them.  A day already covered by a case is skipped, and a day the employee
	attended, was on leave, or that is a rest day or holiday is never touched.
	"""
	from saudi_hr.saudi_hr.admin_api import (
		ABSENCE_CASE_DOCTYPE,
		ABSENCE_CLOSED_STATUS,
		ABSENCE_REGISTERABLE_KEYS,
		DEFAULT_ABSENCE_TYPE,
		_absence_case_for_date,
		_attendance_days,
		_insert_closed_absence_case,
	)

	doc = frappe.get_doc("Saudi Monthly Payroll", doc_name)
	frappe.has_permission("Saudi Monthly Payroll", "write", doc=doc, throw=True)
	if not frappe.has_permission(ABSENCE_CASE_DOCTYPE, "create", throw=False):
		frappe.throw(
			_("You do not have permission to register absence cases.<br>ليس لديك صلاحية لتسجيل حالات الغياب."),
			frappe.PermissionError,
		)

	period = _resolve_attendance_period(doc)
	absence_type = cstr(absence_type or "").strip() or DEFAULT_ABSENCE_TYPE
	note = cstr(note or "").strip()
	description = _(
		"Registered as absence from the payroll bulk action for period {0} to {1}.<br>"
		"تم تسجيل الغياب من إجراء المسير الجماعي للفترة من {0} إلى {1}."
	).format(period["from"], period["to"])
	if note:
		description += "<br>" + frappe.utils.escape_html(note)

	created = 0
	skipped = 0
	employees = []
	for row in doc.employees:
		if not row.employee:
			continue
		registered = 0
		for day in _attendance_days({"from_date": period["from"], "to_date": period["to"]}, row.employee):
			if day.get("status_key") not in ABSENCE_REGISTERABLE_KEYS:
				continue
			day_value = cstr(day.get("date"))
			if not day_value or day_value > today():
				continue
			if _absence_case_for_date(row.employee, day_value):
				skipped += 1
				continue
			_insert_closed_absence_case(row.employee, day_value, absence_type, description)
			created += 1
			registered += 1
		if registered:
			employees.append({"employee": row.employee, "days": registered})

	_add_payroll_audit_comment(
		doc,
		_("Registered {0} absence day(s) across {1} employee(s) for the period {2} to {3}.").format(
			created, len(employees), period["from"], period["to"]
		),
	)
	return {
		"created": created,
		"skipped": skipped,
		"employees": employees,
		"period_from": str(period["from"]),
		"period_to": str(period["to"]),
		"status": ABSENCE_CLOSED_STATUS,
	}


@frappe.whitelist(methods=["GET"])
def absence_type_options():
	"""Absence-type choices for the bulk register dialog, same source as the panel."""
	from saudi_hr.saudi_hr.admin_api import _absence_type_options

	return _absence_type_options()


def _resolve_attendance_period(doc):
	"""The window to read attendance from, rolling on the cut-off day.

	The cycle runs from the day after the previous payroll's cut-off through
	this payroll's cut-off (e.g. 26 Oct - 25 Nov).  An explicit period on the
	document wins; otherwise it is derived from the month, the cut-off day and
	the previous payroll for the same company.
	"""
	if doc.period_from and doc.period_to:
		return {"from": getdate(doc.period_from), "to": getdate(doc.period_to)}

	import calendar as _cal

	month_num = _month_name_to_num(doc.month)
	year = int(doc.year or today()[:4])
	last_day = _cal.monthrange(year, month_num)[1]
	cutoff = max(1, min(cint(doc.period_cutoff_day) or DEFAULT_PERIOD_CUTOFF_DAY, last_day))
	period_to = getdate(f"{year}-{month_num:02d}-{cutoff:02d}")

	previous_to = frappe.db.get_value(
		"Saudi Monthly Payroll",
		{
			"company": doc.company,
			"period_to": ["<", period_to],
			"docstatus": ["<", 2],
			"name": ["!=", doc.name or ""],
		},
		"period_to",
		order_by="period_to desc",
	)
	period_from = add_days(getdate(previous_to), 1) if previous_to else getdate(f"{year}-{month_num:02d}-01")
	if getdate(period_from) > period_to:
		period_from = getdate(f"{year}-{month_num:02d}-01")

	if not doc.period_from:
		doc.period_from = period_from
	if not doc.period_to:
		doc.period_to = period_to
	return {"from": getdate(period_from), "to": period_to}


def _build_attendance_deductions(doc, period):
	"""One result row per payroll employee: counts, deductions and flags."""
	if doc.employees and not frappe.has_permission("Saudi Daily Attendance", "read", throw=False):
		frappe.throw(
			_(
				"Reading attendance is required to generate its deductions. Ask for the Attendance role.<br>"
				"قراءة الحضور مطلوبة لاحتساب خصوماته. اطلب صلاحية الحضور."
			),
			title=_("Missing Attendance Permission / لا توجد صلاحية حضور"),
		)

	results = []
	for row in doc.employees:
		if not row.employee:
			continue
		# Days before joining or after leaving are neither worked nor absent.
		window_from, window_to = _employment_window(row.employee, period)
		counts = _attendance_window_counts(row.employee, window_from, window_to)
		daily_wage = _attendance_daily_wage(row)

		approved_absence = _approved_absence_days(row.employee, window_from, window_to)
		payable_absence = min(flt(counts["absent"]), flt(approved_absence))
		absence_deduction = round(payable_absence * daily_wage, 2)

		# Fines on approved Disciplinary Procedures, then the automatic unexcused
		# absence penalty; both share the five-days'-wage monthly cap (م.92).
		penalty_days = flt(_approved_penalty_days(row.employee, period["from"], period["to"]))
		absence_violations = _absence_violation_penalties(row.employee, period["from"], period["to"])
		scheduled = _employee_has_scheduled_shift(row.employee, period["from"], period["to"])
		violation_days = flt(absence_violations["days"])
		penalty_days_total = penalty_days + violation_days
		penalty_raw = round(penalty_days_total * daily_wage, 2)
		penalty_cap = round(PENALTY_MONTHLY_CAP_DAYS * daily_wage, 2)
		penalty_deduction = round(min(penalty_days * daily_wage, penalty_cap), 2) if daily_wage else 0.0
		violation_deduction = (
			round(min(violation_days * daily_wage, max(0.0, penalty_cap - penalty_deduction)), 2) if daily_wage else 0.0
		)

		# Late and early-leave minutes are deducted pro-rata per minute against
		# the shared 5-day cap. minutes are already grace-adjusted at punch
		# time, so grace is not applied again here. An open/whole-day shift
		# never deducts them.
		hours_per_day = _employee_working_hours_per_day(row.employee)
		per_minute = (daily_wage / hours_per_day / 60.0) if (daily_wage and hours_per_day) else 0.0
		late_minutes = (
			flt(counts["late_minutes"]) + flt(counts.get("early_exit_minutes")) if scheduled else 0.0
		)
		late_raw = round(late_minutes * per_minute, 2) if per_minute else 0.0
		late_deduction = (
			round(min(late_raw, max(0.0, penalty_cap - penalty_deduction - violation_deduction)), 2) if daily_wage else 0.0
		)

		short_flags = [] if scheduled else _short_hours_flags(counts, hours_per_day)

		results.append(
			{
				"employee": row.employee,
				"employee_name": row.employee_name or row.employee,
				"daily_wage": daily_wage,
				"working_days": counts["present"],
				"absence_days": counts["absent"],
				"late_hours": counts["late_hours"],
				"approved_absence_days": round(flt(approved_absence), 2),
				"absence_deduction": absence_deduction,
				"late_deduction": late_deduction,
				"penalty_days": round(penalty_days_total, 2),
				"penalty_deduction": penalty_deduction,
				"violation_days": round(violation_days, 2),
				"violation_deduction": violation_deduction,
				"flags": "\n".join(
					_payable_days_flags(row)
					+ absence_violations["flags"]
					+ _attendance_flags(
						counts, payable_absence, penalty_days_total, penalty_raw, penalty_cap, daily_wage, late_deduction
					)
					+ short_flags
				),
			}
		)
	return results


def _attendance_window_counts(employee, period_from, period_to):
	"""Present/absent/late tallies for one employee inside the window.

	A working day with no attendance row is absence only once an Absence
	Case is registered for it; until then it is counted apart as unrecorded,
	since it usually means punches were not imported yet.
	"""
	from saudi_hr.saudi_hr.admin_api import _attendance_days

	days = _attendance_days({"from_date": period_from, "to_date": period_to}, employee)
	present = absent = unrecorded = late_days = early_exit_days = 0
	late_minutes = early_exit_minutes = 0.0
	worked_hours = []
	for day in days:
		if day.get("future"):
			continue
		status_key = day.get("status_key")
		if status_key == "absent" or (status_key == "missing" and day.get("absence_case")):
			absent += 1
		elif status_key == "missing":
			unrecorded += 1
		elif status_key in ("present", "in_progress", "half_day", "other"):
			present += 1
		hours = flt(day.get("hours"))
		if hours > 0 and day.get("out_time"):
			worked_hours.append(hours)
		minutes = flt(day.get("late_minutes"))
		if minutes > 0:
			late_days += 1
			late_minutes += minutes
		minutes = flt(day.get("early_exit_minutes"))
		if minutes > 0:
			early_exit_days += 1
			early_exit_minutes += minutes
	return {
		"worked_hours": worked_hours,
		"unrecorded": unrecorded,
		"early_exit_days": early_exit_days,
		"early_exit_minutes": round(early_exit_minutes, 1),
		"present": present,
		"absent": absent,
		"late_days": late_days,
		"late_minutes": round(late_minutes, 1),
		"late_hours": round(late_minutes / 60.0, 2),
	}


def _short_hours_flags(counts, hours_per_day):
	"""Note days an employee without fixed hours worked short of the day.

	Drivers and others on an open shift have no start time to be late
	against, so their only measure is the hours worked.  Short days are only
	flagged for HR; nothing is deducted.
	"""
	required = flt(hours_per_day)
	if required <= 0:
		return []
	short = [flt(hours) for hours in counts.get("worked_hours") or [] if flt(hours) < required]
	if not short:
		return []
	missing = round(sum(required - hours for hours in short), 2)
	return [
		_(
			"Open shift: {0} day(s) under {1} working hours, {2} hour(s) short in total. Not deducted; for HR review. / "
			"وردية مفتوحة: {0} يوم أقل من {1} ساعات عمل، بنقص {2} ساعة إجمالاً. لم يُخصم؛ للمراجعة من الموارد البشرية."
		).format(len(short), _fmt_days(required), _fmt_days(missing))
	]


def _employee_working_hours_per_day(employee: str) -> float:
	"""Contract working hours/day, falling back to the standard 8."""
	if not employee:
		return DEFAULT_WORKING_HOURS_PER_DAY
	fields = _existing_fields("Saudi Employment Contract", ["employee", "working_hours_per_day"])
	if "employee" not in fields or "working_hours_per_day" not in fields:
		return DEFAULT_WORKING_HOURS_PER_DAY
	rows = frappe.get_all(
		"Saudi Employment Contract",
		filters={"employee": employee, "docstatus": ["<", 2]},
		fields=["working_hours_per_day"],
		order_by="start_date desc, modified desc",
		limit_page_length=1,
		as_list=False,
	)
	hours = flt(rows[0].get("working_hours_per_day")) if rows else 0.0
	return hours if hours > 0 else DEFAULT_WORKING_HOURS_PER_DAY


def _employee_has_scheduled_shift(employee: str, period_from, period_to) -> bool:
	"""True when the employee worked a timed shift at some point in the window.

	A Shift Assignment can start or end inside the window, and punches with
	no assignment are timed against the attendance location's default shift.
	Either way the attendance row keeps the shift start it was measured
	against, so a row with a real start time counts too.
	"""
	if not employee:
		return False
	if _employee_shift_is_scheduled(employee, period_from) or _employee_shift_is_scheduled(employee, period_to):
		return True
	return _has_timed_attendance(employee, period_from, period_to)


def _has_timed_attendance(employee, period_from, period_to) -> bool:
	"""An attendance row in the window measured against a real shift start."""
	if not frappe.db.exists("DocType", "Saudi Daily Attendance"):
		return False
	if "expected_start_time" not in _existing_fields("Saudi Daily Attendance", ["expected_start_time"]):
		return False
	rows = frappe.get_all(
		"Saudi Daily Attendance",
		filters={
			"employee": employee,
			"docstatus": ["<", 2],
			"attendance_date": ["between", [period_from, period_to]],
			"expected_start_time": ["is", "set"],
		},
		fields=["expected_start_time"],
		limit_page_length=0,
	)
	for row in rows:
		start = get_datetime(row.expected_start_time)
		if start.hour or start.minute:
			return True
	return False


def _employee_shift_is_scheduled(employee: str, on_date) -> bool:
	"""True when the employee's active shift has a real start time.

	An open/whole-day shift (blank, or 00:00-23:59) must never produce a late
	deduction: its "late" minutes are just time-since-midnight, not lateness.
	"""
	from saudi_hr.saudi_hr.attendance_policy import (
		_build_schedule_window,
		_get_shift_assignment,
		_get_shift_type,
	)

	assignment = _get_shift_assignment(employee, on_date)
	shift_type = assignment.shift_type if assignment else None
	if not shift_type:
		return False
	window = _build_schedule_window(on_date, _get_shift_type(shift_type))
	return bool(window.get("expected_start"))


def _approved_absence_days(employee, period_from, period_to):
	"""Absence days covered by a closed Absence Case and inside the window."""
	if not frappe.db.exists("DocType", "Absence Case"):
		return 0.0
	cases = frappe.get_all(
		"Absence Case",
		filters={"employee": employee, "status": APPROVED_ABSENCE_CASE_STATUS},
		fields=["absence_start_date", "absence_end_date"],
	)
	total = 0
	for case in cases:
		total += get_overlap_days(case.absence_start_date, case.absence_end_date, period_from, period_to)
	return total


def _approved_penalty_days(employee, period_from, period_to):
	"""Days' wage owed on approved Disciplinary Procedures inside the window."""
	if not frappe.db.exists("DocType", "Disciplinary Procedure"):
		return 0.0
	meta = frappe.get_meta("Disciplinary Procedure")
	fields = ["penalty_type", "penalty_days", "incident_date"]
	if meta.has_field("recommended_penalty"):
		fields.append("recommended_penalty")

	filters = [
		["employee", "=", employee],
		["status", "in", list(DISCIPLINARY_APPROVED_STATUSES)],
		["incident_date", ">=", period_from],
		["incident_date", "<=", period_to],
	]
	if meta.has_field("hr_manager_approval"):
		filters.append(["hr_manager_approval", "=", 1])

	total = 0.0
	for procedure in frappe.get_all("Disciplinary Procedure", filters=filters, fields=fields):
		total += _procedure_penalty_days(procedure)
	return total


def _procedure_penalty_days(procedure):
	"""One procedure's fine in days' wage; warnings and terminations cost nothing."""
	penalty_type = cstr(procedure.get("penalty_type") or "")
	if "Suspension" in penalty_type or "إيقاف" in penalty_type:
		return flt(procedure.get("penalty_days"))
	recommended = cstr(procedure.get("recommended_penalty") or "").strip()
	if recommended:
		return parse_penalty_to_days(recommended)
	return parse_penalty_to_days(penalty_type)


def _attendance_daily_wage(row):
	"""Daily wage for attendance deductions and fines: (basic + transport) / 30.

	A row cut down to its payable days holds that many thirtieths of the
	monthly wage, so dividing by those days gives back the full daily wage.
	"""
	monthly = flt(getattr(row, "basic_salary", 0.0)) + flt(getattr(row, "transport_allowance", 0.0))
	days = flt(getattr(row, "payable_days", 0.0)) or PAYROLL_MONTH_DAYS
	return round(monthly / days, 2) if flt(getattr(row, "basic_salary", 0.0)) else 0.0


# ─── Joining / leaving inside the payroll period ───────────────────────────────

PAYROLL_MONTH_DAYS = 30


def _employment_dates(employees):
	"""Joining and relieving dates for the given employees, by employee."""
	if not employees:
		return {}
	rows = frappe.get_all(
		"Employee",
		filters={"name": ["in", list(employees)]},
		fields=["name", "date_of_joining", "relieving_date"],
		limit_page_length=0,
	)
	return {row.get("name"): row for row in rows or [] if isinstance(row, dict) and row.get("name")}


def _payable_days(date_of_joining, relieving_date, period):
	"""Days of the period the employee is paid for, on a 30-day month.

	None means the whole period (a full month's salary). Otherwise the
	days from joining (or the period start) to leaving (or the period end)
	counted as if every month had 30 days, so a 31-day month or a short
	February never changes the result; 0 when the employee was not employed
	in the period.
	"""
	period_from, period_to = getdate(period["from"]), getdate(period["to"])
	start = max(period_from, getdate(date_of_joining)) if date_of_joining else period_from
	end = min(period_to, getdate(relieving_date)) if relieving_date else period_to
	if start == period_from and end == period_to:
		return None
	if end < start:
		return 0
	return max(1, min(_days_30(start, end), PAYROLL_MONTH_DAYS))


def _day_of_30_day_month(date):
	"""The day number in a 30-day month: the 31st and the end of February are day 30."""
	import calendar as _cal

	if date.day == 31 or (date.month == 2 and date.day == _cal.monthrange(date.year, 2)[1]):
		return 30
	return date.day


def _days_30(start, end):
	"""Days from start to end inclusive, counting every month as 30 days."""
	return (
		(end.year - start.year) * 360
		+ (end.month - start.month) * 30
		+ _day_of_30_day_month(end)
		- _day_of_30_day_month(start)
		+ 1
	)


def _prorate(monthly_amount, payable_days):
	return round(flt(monthly_amount) * payable_days / PAYROLL_MONTH_DAYS, 2)


def _employment_window(employee, period):
	"""The part of the period between the employee's joining and leaving."""
	dates = frappe.db.get_value("Employee", employee, ["date_of_joining", "relieving_date"], as_dict=True) or {}
	start, end = getdate(period["from"]), getdate(period["to"])
	if dates.get("date_of_joining") and getdate(dates["date_of_joining"]) > start:
		start = getdate(dates["date_of_joining"])
	if dates.get("relieving_date") and getdate(dates["relieving_date"]) < end:
		end = getdate(dates["relieving_date"])
	if end < start:
		return getdate(period["from"]), add_days(getdate(period["from"]), -1)
	return start, end


def _payable_days_flag(payable_days, dates, full_components):
	if not payable_days:
		return ""
	return _(
		"Partial month: paid for {0} of {1} days (joined {2}, left {3}); full monthly salary {4}. / "
		"راتب جزئي: مستحق عن {0} من {1} يوماً (الالتحاق {2}، المغادرة {3})؛ الراتب الشهري الكامل {4}."
	).format(
		_fmt_days(payable_days),
		PAYROLL_MONTH_DAYS,
		dates.get("date_of_joining") or "-",
		dates.get("relieving_date") or "-",
		f"{round(sum(flt(value) for value in full_components), 2):,.2f}",
	)


def _payable_days_flags(row):
	"""Keep the partial-month note when attendance rewrites the row's flags."""
	payable_days = flt(getattr(row, "payable_days", 0.0))
	if not payable_days:
		return []
	monthly = [
		flt(getattr(row, field, 0.0)) * PAYROLL_MONTH_DAYS / payable_days
		for field in ("basic_salary", "housing_allowance", "transport_allowance", "other_allowances")
	]
	dates = frappe.db.get_value("Employee", row.employee, ["date_of_joining", "relieving_date"], as_dict=True) or {}
	return [_payable_days_flag(payable_days, dates, monthly)]


def _get_outside_period_warning(employee_label, dates, period):
	return _(
		"{0} was not employed between {1} and {2} (joined {3}, left {4}), so no salary row was added. / "
		"{0} لم يكن على رأس العمل بين {1} و{2} (الالتحاق {3}، المغادرة {4})، فلم يُضف له صف راتب."
	).format(
		employee_label,
		period["from"],
		period["to"],
		dates.get("date_of_joining") or "-",
		dates.get("relieving_date") or "-",
	)


def _absence_violation_band(days):
	"""Catalogue code for a run of consecutive unexcused absent days."""
	for low, high, code in ABSENCE_VIOLATION_BANDS:
		if low <= days <= high:
			return code
	return ABSENCE_TERMINATION_CODE if days > 0 else None


def _contract_year_start(anchor, on_date):
	"""Latest anniversary of ``anchor`` on or before ``on_date``."""
	on_date = getdate(on_date)
	if not anchor:
		return getdate(f"{on_date.year}-01-01")
	anchor = getdate(anchor)

	def _anniversary(year):
		try:
			return anchor.replace(year=year)
		except ValueError:  # 29 Feb in a non-leap year
			return anchor.replace(year=year, day=28)

	start = _anniversary(on_date.year)
	return start if start <= on_date else _anniversary(on_date.year - 1)


def _contract_year_anchor(employee):
	"""Start of the employee's contract, falling back to the joining date."""
	if frappe.db.exists("DocType", "Saudi Employment Contract"):
		start = frappe.db.get_value(
			"Saudi Employment Contract",
			{"employee": employee, "docstatus": 1},
			"start_date",
			order_by="start_date desc",
		)
		if start:
			return start
	return frappe.db.get_value("Employee", employee, "date_of_joining")


def _unexcused_absence_runs(employee, since, until):
	"""Closed unexcused absence cases merged into runs of consecutive days.

	Bulk registration closes one case per day, so adjacent cases are joined,
	also across a weekend or holiday that falls between them (absent on
	Thursday and Sunday is one continuous absence).  Only working days count
	towards the run's length.
	A run linked to a Disciplinary Procedure keeps that link so its fine is
	left to the procedure and not charged twice.
	"""
	if not frappe.db.exists("DocType", "Absence Case"):
		return []
	cases = frappe.get_all(
		"Absence Case",
		filters={
			"employee": employee,
			"status": APPROVED_ABSENCE_CASE_STATUS,
			"absence_type": ["in", list(UNEXCUSED_ABSENCE_TYPES)],
			"absence_start_date": ["<=", until],
		},
		fields=["absence_start_date", "absence_end_date", "disciplinary_procedure"],
	)
	from saudi_hr.saudi_hr.admin_api import _holiday_dates

	off_days = {getdate(day) for day in _holiday_dates(employee, since, until)}
	days = {}
	for case in cases:
		start = getdate(case.absence_start_date)
		end = getdate(case.absence_end_date or case.absence_start_date)
		day = max(start, getdate(since))
		while day <= min(end, getdate(until)):
			if day not in off_days:
				days[day] = days.get(day) or case.disciplinary_procedure
			day = add_days(day, 1)

	runs = []
	for day in sorted(days):
		if runs and _only_off_days_between(runs[-1]["end"], day, off_days):
			runs[-1]["end"] = day
			runs[-1]["days"] += 1
			runs[-1]["procedure"] = runs[-1]["procedure"] or days[day]
		else:
			runs.append({"start": day, "end": day, "days": 1, "procedure": days[day]})
	return runs


def _only_off_days_between(previous, day, off_days):
	"""True when every day strictly between the two dates is a rest day."""
	gap_day = add_days(previous, 1)
	while gap_day < day:
		if gap_day not in off_days:
			return False
		gap_day = add_days(gap_day, 1)
	return True


def _absence_violation_catalog():
	return _violation_catalog(ABSENCE_VIOLATION_FALLBACK)


def _violation_catalog(fallback):
	"""Penalty columns per code, from the catalogue or the table itself."""
	penalties = dict(fallback)
	if frappe.db.exists("DocType", "Disciplinary Violation Catalog"):
		for entry in frappe.get_all(
			"Disciplinary Violation Catalog",
			filters={"violation_code": ["in", list(penalties)], "status": ["!=", "Inactive / غير نشط"]},
			fields=["violation_code", "penalty_first", "penalty_second", "penalty_third", "penalty_fourth"],
		):
			penalties[entry.violation_code] = (
				entry.penalty_first,
				entry.penalty_second,
				entry.penalty_third,
				entry.penalty_fourth,
			)
	return penalties


def _absence_violation_penalties(employee, period_from, period_to):
	"""Days' wage of fines owed for unexcused absence runs ending in the window.

	The fine comes on top of the absent days' wage (deducted separately) and
	escalates with each repeat of the same item inside the contract year.
	Non-monetary outcomes (promotion delay, termination) only raise a flag.
	"""
	result = {"days": 0.0, "flags": []}
	if not employee:
		return result
	period_from, period_to = getdate(period_from), getdate(period_to)
	anchor = _contract_year_anchor(employee)
	history_from = add_days(_contract_year_start(anchor, period_from), -15)
	runs = _unexcused_absence_runs(employee, history_from, period_to)
	if not runs:
		return result

	catalog = _absence_violation_catalog()
	for run in runs:
		if not (period_from <= run["end"] <= period_to):
			continue
		year_start = _contract_year_start(anchor, run["start"])
		code = _absence_violation_band(run["days"])
		label = _("{0} day(s) of unexcused absence from {1} / غياب بدون عذر {0} يوم من {1}").format(
			_fmt_days(run["days"]), run["start"]
		)
		if code == ABSENCE_TERMINATION_CODE:
			result["flags"].append(
				_("{0}: over fifteen consecutive days; termination under Article 80 needs an HR decision. / تجاوز خمسة عشر يوماً متصلة؛ الفصل طبقاً للمادة 80 يحتاج قرار الموارد البشرية.").format(label)
			)
			continue

		occurrence = 1 + sum(
			1
			for prior in runs
			if prior["end"] < run["start"] and prior["start"] >= year_start and _absence_violation_band(prior["days"]) == code
		)
		column = min(occurrence, 4)
		penalty_text = cstr((catalog.get(code) or ("", "", "", ""))[column - 1] or "")
		days = min(parse_penalty_to_days(penalty_text), SINGLE_VIOLATION_CAP_DAYS)
		occurrence_label = _("{0}, occurrence {1} in the contract year / المرة {1} في السنة العقدية").format(code, occurrence)

		if run["procedure"]:
			result["flags"].append(
				_("{0} ({1}): fine left to Disciplinary Procedure {2}. / الجزاء متروك للإجراء التأديبي {2}.").format(
					label, occurrence_label, run["procedure"]
				)
			)
			continue
		if days > 0:
			result["days"] += days
			result["flags"].append(
				_("{0} ({1}): fine {2} day(s) wage on top of the absent days. / جزاء {2} يوم أجر إضافة إلى أجر أيام الغياب.").format(
					label, occurrence_label, _fmt_days(days)
				)
			)
		else:
			result["flags"].append(
				_("{0} ({1}): penalty \"{2}\" is not a wage fine and needs an HR decision. / الجزاء ليس خصماً من الأجر ويحتاج قرار الموارد البشرية.").format(
					label, occurrence_label, penalty_text or "-"
				)
			)
		if occurrence > 4:
			result["flags"].append(
				_("{0}: repeated more than four times; review the employee's file. / تكررت أكثر من أربع مرات؛ راجع ملف الموظف.").format(label)
			)

	year_start = _contract_year_start(anchor, period_to)
	year_days = sum(run["days"] for run in runs if run["start"] >= year_start)
	if year_days > ABSENCE_INTERMITTENT_LIMIT_DAYS:
		result["flags"].append(
			_("Unexcused absence totals {0} days in the contract year (over 30); termination under Article 80 needs an HR decision. / مجموع الغياب بدون عذر {0} يوماً في السنة العقدية (أكثر من 30)؛ الفصل طبقاً للمادة 80 يحتاج قرار الموارد البشرية.").format(year_days)
		)
	result["days"] = round(result["days"], 4)
	return result


def _attendance_flags(counts, payable_absence, penalty_days, penalty_raw, penalty_cap, daily_wage, late_deduction=0.0):
	flags = []
	uncovered = flt(counts["absent"]) - flt(payable_absence)
	if uncovered > 0:
		flags.append(
			_(
				"{0} absent day(s) with no closed Absence Case; not deducted. / "
				"{0} يوم غياب بدون حالة غياب مغلقة؛ لم يُخصم."
			).format(_fmt_days(uncovered))
		)
	if counts.get("unrecorded"):
		flags.append(
			_(
				"{0} working day(s) with no attendance record (punches not imported?); not counted as absence. / "
				"{0} يوم عمل بدون سجل حضور (لم تُستورد البصمات؟)؛ لم يُحتسب غياباً."
			).format(counts["unrecorded"])
		)
	if counts["late_days"]:
		if flt(late_deduction) > 0:
			flags.append(
				_(
					"{0} late day(s), {1} hour(s). Deducted from late hours in payroll. / "
					"{0} يوم تأخير، {1} ساعة. مُخصم من ساعات التأخر في الرواتب."
				).format(counts["late_days"], counts["late_hours"])
			)
		else:
			flags.append(
				_(
					"{0} late day(s), {1} hour(s). Not deducted (open shift, or capped at five days' wage). / "
					"{0} يوم تأخير، {1} ساعة. لم يُخصم (وردية مفتوحة، أو ضمن حد خمسة أيام أجر)."
				).format(counts["late_days"], counts["late_hours"])
			)
	if counts.get("early_exit_days"):
		flags.append(
			_(
				"{0} early-leave day(s), {1} minute(s). Deducted with late time where the cap allows. / "
				"{0} يوم انصراف مبكر، {1} دقيقة. مُخصم مع وقت التأخير ضمن حد خمسة أيام أجر."
			).format(counts["early_exit_days"], _fmt_days(counts.get("early_exit_minutes")))
		)
	if penalty_days and daily_wage and flt(penalty_raw) > flt(penalty_cap):
		flags.append(
			_(
				"Disciplinary fine capped at five days' wage. / تم تحديد الجزاء التأديبي بحد أقصى خمسة أيام أجر."
			)
		)
	return flags


def _fmt_days(value):
	return f"{flt(value):g}"


def _attendance_generated_employee_labels(doc):
	"""Employees whose rows carry an attendance flag already."""
	labels = []
	for row in doc.employees or []:
		if cstr(getattr(row, "attendance_flags", "")).strip():
			labels.append(row.employee_name or row.employee)
	return labels


def _get_attendance_reset_warning(names):
	sample = ", ".join(names[:5])
	extra = _(" (+{0} more)").format(len(names) - 5) if len(names) > 5 else ""
	return _(
		"Fetch Employees rebuilds the rows and clears the attendance deductions generated earlier for {0}{1}. "
		"Press Generate Attendance & Deductions again afterwards. / "
		"جلب الموظفين يعيد بناء الصفوف ويمسح خصومات الحضور المحتسبة سابقاً لـ {0}{1}. "
		"اضغط احتساب الحضور والخصومات مرة أخرى بعد ذلك."
	).format(sample, extra)


@frappe.whitelist()
def calculate_employee_row(employee: str, month: str, year: int):
	"""
	حساب الراتب الشهري لموظف واحد وإرجاع dict للتحديث في الواجهة.
	"""
	emp_doc = frappe.get_all(
		"Employee",
		filters={"name": employee},
		fields=_get_employee_fetch_fields(),
		limit=1,
	)
	if not emp_doc:
		frappe.throw(_("Employee not found"))
	row = _build_employee_row(emp_doc[0], month, int(year))
	return row


@frappe.whitelist(methods=["POST"])
def import_payroll_workbook(doc_name: str, file_url: str | None = None):
	"""استيراد ملف رواتب خارجي إلى كشف الرواتب الشهري."""
	doc = frappe.get_doc("Saudi Monthly Payroll", doc_name)
	frappe.has_permission("Saudi Monthly Payroll", "write", doc=doc, throw=True)

	workbook_url = file_url or doc.source_workbook
	if not workbook_url:
		frappe.throw(_("Attach the source payroll workbook first.<br>أرفق ملف الرواتب المصدر أولاً."))

	analysis = _preview_payroll_workbook(doc.company, workbook_url)
	import_rows = analysis["import_rows"]
	warnings = analysis["warnings"]
	validation_summary = _validate_payroll_workbook_rows(doc.company, _extract_source_workbook_rows(_get_attached_file_content(workbook_url)))
	if validation_summary["error_count"]:
		sample_errors = "<br>".join(validation_summary["errors"][:10])
		extra_errors = max(validation_summary["error_count"] - 10, 0)
		extra_text = _("<br>ويوجد {0} أخطاء إضافية.").format(extra_errors) if extra_errors else ""
		frappe.throw(
			_(
				"لا يمكن استيراد ملف الرواتب قبل معالجة أخطاء التحقق.<br>{0}{1}"
			).format(sample_errors, extra_text),
			title=_("أخطاء مانعة في ملف الرواتب / Blocking Payroll Workbook Errors"),
		)

	if validation_summary.get("critical_warning_count"):
		sample_warnings = "<br>".join(validation_summary.get("critical_warnings", [])[:10])
		extra_warnings = max(validation_summary["critical_warning_count"] - 10, 0)
		extra_text = _("<br>ويوجد {0} تحذيرات حرجة إضافية.").format(extra_warnings) if extra_warnings else ""
		frappe.throw(
			_(
				"لا يمكن استيراد ملف الرواتب قبل معالجة التحذيرات الحرجة التالية.<br>{0}{1}"
			).format(sample_warnings, extra_text),
			title=_("Critical Workbook Warnings / تحذيرات حرجة في ملف الرواتب"),
		)

	if not import_rows:
		frappe.throw(
			_(
				"Could not import any payroll rows from the workbook. "
				f"Employees in company: {analysis['company_employee_count']}. "
				f"Unmatched workbook rows: {analysis['unmatched_rows']}. "
				f"Sample IDs: {', '.join(analysis['sample_unmatched'][:5]) or 'N/A'}"
				"<br>تعذّر استيراد أي صفوف رواتب من الملف بسبب عدم وجود مطابقة مع بيانات الموظفين الحالية."
			),
			title=_("No Importable Rows / لا توجد صفوف قابلة للاستيراد"),
		)

	doc.source_workbook = workbook_url
	doc.set("employees", [])
	for row in import_rows:
		doc.append("employees", row)

	auto_create_result = _auto_create_missing_employees_for_import(doc)
	enriched_count = _sync_linked_employee_master_fields_from_payroll(
		doc,
		set(auto_create_result.get("created_employees") or []),
	)

	doc._recalculate_employee_rows()
	doc._recalculate_totals()
	expected_overtime = round(sum(flt(row.get("overtime_addition")) for row in import_rows), 2)
	expected_overtime_rows = sum(1 for row in import_rows if flt(row.get("overtime_addition")))
	if abs(flt(doc.total_overtime) - expected_overtime) > 0.01:
		frappe.throw(
			_(
				"Overtime integrity check failed after importing the workbook. Expected {0:.2f}, but the payroll contains {1:.2f}. "
				"No partial result was accepted.<br>"
				"فشل تحقق سلامة العمل الإضافي بعد استيراد الملف. المتوقع {0:.2f} بينما يحتوي المسير على {1:.2f}. "
				"لم يتم اعتماد نتيجة جزئية."
			).format(expected_overtime, flt(doc.total_overtime)),
			title=_("Overtime Import Integrity Error / خطأ سلامة استيراد الإضافي"),
		)
	doc.save()
	_add_payroll_audit_comment(
		doc,
		_("Imported {0} payroll rows from workbook {1}. Warnings: {2}. Auto-created employees: {3}. Enriched employee masters: {4}. Remaining unlinked rows: {5}.").format(
			len(import_rows),
			workbook_url,
			len(warnings),
			auto_create_result["created_count"],
			enriched_count,
			auto_create_result["remaining_unlinked_rows"],
		),
	)

	return {
		"count": len(import_rows),
		"warnings": warnings,
		"total_net": doc.total_net_payable,
		"total_overtime": doc.total_overtime,
		"overtime_rows": expected_overtime_rows,
		"auto_create_enabled": auto_create_result["enabled"],
		"created_count": auto_create_result["created_count"],
		"enriched_employee_count": enriched_count,
		"linked_count": auto_create_result["linked_count"],
		"skipped": auto_create_result["skipped"],
		"remaining_unlinked_rows": auto_create_result["remaining_unlinked_rows"],
	}


@frappe.whitelist()
def preview_payroll_workbook_import(doc_name: str, file_url: str | None = None):
	"""معاينة ملف الرواتب قبل الاستيراد وإظهار نسبة المطابقة."""
	doc = frappe.get_doc("Saudi Monthly Payroll", doc_name)
	frappe.has_permission("Saudi Monthly Payroll", "read", doc=doc, throw=True)
	workbook_url = file_url or doc.source_workbook
	if not workbook_url:
		frappe.throw(_("Attach the source payroll workbook first.<br>أرفق ملف الرواتب المصدر أولاً."))
	return _preview_payroll_workbook(doc.company, workbook_url)


@frappe.whitelist()
def validate_payroll_workbook(doc_name: str, file_url: str | None = None):
	"""التحقق من ملف الرواتب قبل الاستيراد مع إظهار الأخطاء والتحذيرات."""
	doc = frappe.get_doc("Saudi Monthly Payroll", doc_name)
	frappe.has_permission("Saudi Monthly Payroll", "read", doc=doc, throw=True)
	workbook_url = file_url or doc.source_workbook
	if not workbook_url:
		frappe.throw(_("Attach the source payroll workbook first.<br>أرفق ملف الرواتب المصدر أولاً."))

	raw_rows = _extract_source_workbook_rows(_get_attached_file_content(workbook_url))
	return _validate_payroll_workbook_rows(doc.company, raw_rows)


@frappe.whitelist()
def download_payroll_workbook_gap_report(doc_name: str, file_url: str | None = None):
	"""إنشاء ملف Excel لصفوف الرواتب غير المطابقة مع بيانات الموظفين الحالية."""
	doc = frappe.get_doc("Saudi Monthly Payroll", doc_name)
	frappe.has_permission("Saudi Monthly Payroll", "read", doc=doc, throw=True)
	workbook_url = file_url or doc.source_workbook
	if not workbook_url:
		frappe.throw(_("Attach the source payroll workbook first.<br>أرفق ملف الرواتب المصدر أولاً."))

	summary = _preview_payroll_workbook(doc.company, workbook_url)
	gap_rows = _build_gap_report_rows(summary.get("unmatched_details", []))
	if len(gap_rows) == 1:
		frappe.throw(
			_("No unmatched workbook rows were found.<br>لا توجد صفوف غير مطابقة في ملف الرواتب."),
			title=_("No Gaps / لا توجد فجوات"),
		)

	file_name = f"payroll-workbook-gaps-{doc.name}.xlsx"
	file_doc = save_file(file_name, make_xlsx(gap_rows, "Payroll Gaps").getvalue(), doc.doctype, doc.name, is_private=1)
	return {"file_url": file_doc.file_url, "file_name": file_doc.file_name, "row_count": len(gap_rows) - 1}


@frappe.whitelist()
def download_payroll_import_template(doc_name: str):
	"""إنشاء قالب Excel فارغ لرفع الرواتب دفعة واحدة مع تعليمات مبسطة."""
	doc = frappe.get_doc("Saudi Monthly Payroll", doc_name)
	frappe.has_permission("Saudi Monthly Payroll", "read", doc=doc, throw=True)

	file_name = f"payroll-import-template-{doc.name}-{frappe.generate_hash(length=6)}.xlsx"
	file_doc = save_file(
		file_name,
		_build_payroll_import_template_workbook(doc).getvalue(),
		doc.doctype,
		doc.name,
		is_private=1,
	)
	return {"file_url": file_doc.file_url, "file_name": file_doc.file_name}


@frappe.whitelist()
def download_simple_payroll_import_template(doc_name: str):
	"""إنشاء قالب Excel عربي مبسط للمستخدم النهائي مع ورقة إدخال واحدة وإرشادات مختصرة."""
	doc = frappe.get_doc("Saudi Monthly Payroll", doc_name)
	frappe.has_permission("Saudi Monthly Payroll", "read", doc=doc, throw=True)

	file_name = f"payroll-import-template-simple-{doc.name}-{frappe.generate_hash(length=6)}.xlsx"
	file_doc = save_file(
		file_name,
		_build_simple_payroll_import_template_workbook(doc).getvalue(),
		doc.doctype,
		doc.name,
		is_private=1,
	)
	return {"file_url": file_doc.file_url, "file_name": file_doc.file_name}


@frappe.whitelist()
def download_employee_setup_template(doc_name: str, file_url: str | None = None):
	"""إنشاء قالب إعداد موظفين من صفوف الرواتب غير المطابقة."""
	doc = frappe.get_doc("Saudi Monthly Payroll", doc_name)
	frappe.has_permission("Saudi Monthly Payroll", "read", doc=doc, throw=True)
	workbook_url = file_url or doc.source_workbook
	if not workbook_url:
		frappe.throw(_("Attach the source payroll workbook first.<br>أرفق ملف الرواتب المصدر أولاً."))

	summary = _preview_payroll_workbook(doc.company, workbook_url)
	template_rows = _build_employee_setup_template_rows(doc.company, summary.get("unmatched_details", []))
	if len(template_rows) == 1:
		frappe.throw(
			_("No unmatched workbook rows were found.<br>لا توجد صفوف غير مطابقة في ملف الرواتب."),
			title=_("No Gaps / لا توجد فجوات"),
		)

	file_name = f"employee-setup-template-{doc.name}.xlsx"
	file_doc = save_file(file_name, make_xlsx(template_rows, "Employee Setup").getvalue(), doc.doctype, doc.name, is_private=1)
	return {"file_url": file_doc.file_url, "file_name": file_doc.file_name, "row_count": len(template_rows) - 1}


@frappe.whitelist()
def download_bank_transfer_sheet(doc_name: str):
	"""إنشاء ملف الحوالات البنكية بصيغة Excel جاهزة للرفع في البنك."""
	doc = frappe.get_doc("Saudi Monthly Payroll", doc_name)
	frappe.has_permission("Saudi Monthly Payroll", "read", doc=doc, throw=True)

	file_name = f"bank-transfer-sheet-{doc.name}-{frappe.generate_hash(length=6)}.xlsx"
	file_doc = save_file(
		file_name,
		_build_bank_transfer_sheet_workbook(doc).getvalue(),
		doc.doctype,
		doc.name,
		is_private=1,
	)
	return {
		"file_url": file_doc.file_url,
		"file_name": file_doc.file_name,
		"row_count": len(doc.employees or []),
	}


@frappe.whitelist()
def download_payroll_detail_sheet(doc_name: str):
	"""ملف Excel لكل موظفي المسير: مكونات الراتب وتفصيل كل خصم والصافي."""
	doc = frappe.get_doc("Saudi Monthly Payroll", doc_name)
	frappe.has_permission("Saudi Monthly Payroll", "read", doc=doc, throw=True)

	file_name = f"payroll-detail-{doc.name}-{frappe.generate_hash(length=6)}.xlsx"
	file_doc = save_file(
		file_name,
		_build_payroll_detail_sheet_workbook(doc).getvalue(),
		doc.doctype,
		doc.name,
		is_private=1,
	)
	return {
		"file_url": file_doc.file_url,
		"file_name": file_doc.file_name,
		"row_count": len(doc.employees or []),
	}


def _employee_number(emp: dict) -> str:
	"""The employee's number for payroll sheets, falling back to the record ID."""
	return cstr(emp.get("employee_number") or emp.get("name") or "").strip()


def _detail_sheet_employee_info(rows) -> dict[str, dict]:
	"""Employee number and designation for rows that do not carry them."""
	missing = [
		row.get("employee")
		for row in rows
		if row.get("employee")
		and not (cstr(row.get("payroll_employee_id") or "").strip() and cstr(row.get("designation") or "").strip())
	]
	if not missing:
		return {}
	fields = [f for f in ("name", "employee_number", "designation") if f == "name" or frappe.get_meta("Employee").has_field(f)]
	info = {}
	for employee in frappe.get_all("Employee", filters={"name": ["in", missing]}, fields=fields, limit_page_length=0):
		info[employee.name] = {
			"payroll_employee_id": _employee_number(employee),
			"designation": employee.get("designation") or "",
		}
	return info


def _payroll_adjustments_by_employee(doc) -> dict[str, dict]:
	"""مجموع بنود التعديل لكل موظف، بنفس منطق إعادة احتساب الصفوف."""
	adjustments = {}
	for item in getattr(doc, "adjustment_items", []) or []:
		employee = getattr(item, "employee", None)
		if not employee:
			continue
		bucket = adjustments.setdefault(employee, {"additions": 0.0, "deductions": 0.0})
		item_type = item.item_type or ""
		if "Addition" in item_type or "إضافة" in item_type:
			bucket["additions"] += flt(item.amount)
		else:
			bucket["deductions"] += flt(item.amount)
	return adjustments


def _build_payroll_detail_sheet_workbook(doc) -> BytesIO:
	rows = doc.employees or []
	if not rows:
		frappe.throw(
			_("No payroll rows were found on this document.<br>لا توجد صفوف موظفين في هذا المسير."),
			title=_("Empty Payroll / مسير فارغ"),
		)

	adjustments = _payroll_adjustments_by_employee(doc)
	employee_info = _detail_sheet_employee_info(rows)
	column_count = len(PAYROLL_DETAIL_SHEET_COLUMNS)
	header_row = 3
	first_data_row = header_row + 1

	workbook = Workbook()
	sheet = workbook.active
	sheet.title = "Payroll Detail"
	sheet.sheet_view.rightToLeft = True

	bold_font = Font(bold=True)
	header_fill = PatternFill(fill_type="solid", fgColor="EAF2E3")
	total_fill = PatternFill(fill_type="solid", fgColor="F2F2F2")
	center = Alignment(horizontal="center", vertical="center", wrap_text=True)
	money_format = "#,##0.00"

	title = sheet.cell(row=1, column=1, value=f"كشف تفصيل الرواتب والخصومات - {doc.company or ''} - {doc.period_label or ''}")
	title.font = Font(bold=True, size=14)
	sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=column_count)
	if doc.period_from and doc.period_to:
		sheet.cell(row=2, column=1, value=f"فترة الحضور: {doc.period_from} إلى {doc.period_to}")

	for column_index, (header, _key, numeric) in enumerate(PAYROLL_DETAIL_SHEET_COLUMNS, start=1):
		cell = sheet.cell(row=header_row, column=column_index, value=header)
		cell.font = bold_font
		cell.fill = header_fill
		cell.alignment = center
		width = 14 if numeric else 18
		if _key in ("employee_name", "attendance_flags"):
			width = 30 if _key == "employee_name" else 60
		sheet.column_dimensions[cell.column_letter].width = width
	sheet.row_dimensions[header_row].height = 32

	totals = [0.0] * column_count
	for offset, row in enumerate(rows):
		row_index = first_data_row + offset
		adj = adjustments.get(row.get("employee") or "", {})
		for column_index, (_header, key, numeric) in enumerate(PAYROLL_DETAIL_SHEET_COLUMNS, start=1):
			if key == "_index":
				value = offset + 1
			elif key == "_department":
				value = cstr(row.get("department") or row.get("workbook_department") or "").strip()
			elif key in ("payroll_employee_id", "designation") and not cstr(row.get(key) or "").strip():
				# Rows built by Fetch Employees before it copied these from the employee.
				value = cstr(employee_info.get(row.get("employee") or "", {}).get(key) or "").strip()
			elif key == "_adjustment_additions":
				value = flt(adj.get("additions"), 2)
			elif key == "_adjustment_deductions":
				value = flt(adj.get("deductions"), 2)
			elif numeric:
				value = flt(row.get(key), 2)
			else:
				value = cstr(row.get(key) or "").strip()
			cell = sheet.cell(row=row_index, column=column_index, value=value)
			if numeric:
				cell.number_format = money_format
				totals[column_index - 1] += flt(value)

	total_row = first_data_row + len(rows)
	for column_index, (_header, key, numeric) in enumerate(PAYROLL_DETAIL_SHEET_COLUMNS, start=1):
		cell = sheet.cell(row=total_row, column=column_index)
		cell.font = bold_font
		cell.fill = total_fill
		if key == "employee_name":
			cell.value = f"الإجمالي ({len(rows)} موظف)"
		elif numeric:
			cell.value = round(totals[column_index - 1], 2)
			cell.number_format = money_format

	sheet.freeze_panes = sheet.cell(row=first_data_row, column=4)
	last_column = sheet.cell(row=header_row, column=column_count).column_letter
	sheet.auto_filter.ref = f"A{header_row}:{last_column}{total_row - 1}"

	output = BytesIO()
	workbook.save(output)
	output.seek(0)
	return output


def _bank_transfer_sheet_notes(doc) -> str:
	"""قيمة عمود ملاحظات في ملف الحوالات البنكية: راتب شهر {رقم}."""
	month_number = _month_name_to_num(doc.month)
	return f"راتب شهر {month_number}"


def _existing_fields(doctype: str, candidate_fields: list[str]) -> list[str]:
	if not frappe.db.exists("DocType", doctype):
		return []
	meta = frappe.get_meta(doctype)
	return [f for f in candidate_fields if f == "name" or meta.has_field(f)]


def _bank_transfer_employee_lookup(employees: list[str]) -> dict[str, dict]:
	"""جمع بيانات الهوية والبنك للموظفين مع بديل من عقد العمل أو تصريح العمل."""
	lookup = {emp: {} for emp in employees if emp}
	if not lookup:
		return lookup

	for row in frappe.get_all(
		"Employee",
		filters={"name": ["in", list(lookup)]},
		fields=_existing_fields(
			"Employee",
			["name", "iban", "bank_name", "custom_id_number", "custom_id_type"],
		),
		limit_page_length=0,
		as_list=False,
	):
		emp = row.get("name")
		if emp in lookup:
			lookup[emp] = {
				"id_number": cstr(row.get("custom_id_number") or "").strip(),
				"id_type": cstr(row.get("custom_id_type") or "").strip(),
				"iban": cstr(row.get("iban") or "").strip(),
				"bank_name": cstr(row.get("bank_name") or "").strip(),
			}

	for doctype, candidate_fields in (
		("Saudi Employment Contract", ["employee", "iqama_number"]),
		("Work Permit Iqama", ["employee", "iqama_number"]),
	):
		fields = _existing_fields(doctype, candidate_fields)
		if "employee" not in fields or "iqama_number" not in fields:
			continue
		for row in frappe.get_all(
			doctype,
			filters={"employee": ["in", list(lookup)]},
			fields=fields,
			order_by="modified desc",
			limit_page_length=0,
			as_list=False,
		):
			emp = row.get("employee")
			if emp in lookup and not lookup[emp].get("id_number") and row.get("iqama_number"):
				lookup[emp]["id_number"] = cstr(row.get("iqama_number")).strip()

	return lookup


def _build_bank_transfer_sheet_workbook(doc) -> BytesIO:
	rows = doc.employees or []
	if not rows:
		frappe.throw(
			_("No payroll rows were found on this document.<br>لا توجد صفوف موظفين في هذا المسير."),
			title=_("Empty Payroll / مسير فارغ"),
		)

	employees = [cstr(row.get("employee") or "").strip() for row in rows]
	lookup = _bank_transfer_employee_lookup(employees)
	notes = _bank_transfer_sheet_notes(doc)

	workbook = Workbook()
	sheet = workbook.active
	sheet.title = "Bank Transfer"
	sheet.sheet_view.rightToLeft = True

	header_fill = PatternFill(fill_type="solid", fgColor="EAF2E3")
	bold_font = Font(bold=True)
	header_alignment = Alignment(horizontal="center", vertical="center")

	for column_index, header in enumerate(BANK_TRANSFER_SHEET_HEADERS, start=1):
		cell = sheet.cell(row=1, column=column_index, value=header)
		cell.font = bold_font
		cell.fill = header_fill
		cell.alignment = header_alignment
		sheet.column_dimensions[cell.column_letter].width = 22

	sheet.freeze_panes = "A2"
	sheet.auto_filter.ref = (
		f"A1:{sheet.cell(row=1, column=len(BANK_TRANSFER_SHEET_HEADERS)).column_letter}{len(rows) + 1}"
	)

	for row_index, row in enumerate(rows, start=2):
		emp = cstr(row.get("employee") or "").strip()
		details = lookup.get(emp) or {}
		values = [
			details.get("bank_name", ""),
			details.get("iban", ""),
			flt(row.get("net_salary"), 2),
			notes,
			cstr(row.get("employee_name") or "").strip(),
			details.get("id_number", ""),
			cstr(row.get("work_location") or "").strip() or "جدة",
			flt(row.get("basic_salary"), 2),
			flt(row.get("housing_allowance"), 2),
			round(flt(row.get("transport_allowance")) + flt(row.get("other_allowances")), 2),
			flt(row.get("total_deductions"), 2),
		]
		for column_index, value in enumerate(values, start=1):
			sheet.cell(row=row_index, column=column_index, value=value)

	output = BytesIO()
	workbook.save(output)
	output.seek(0)
	return output


@frappe.whitelist(methods=["POST"])
def import_employee_setup_workbook(doc_name: str, file_url: str | None = None):
	"""استيراد ملف إعداد الموظفين المكتمل وإنشاء سجلات Employee الناقصة."""
	doc = frappe.get_doc("Saudi Monthly Payroll", doc_name)
	frappe.has_permission("Saudi Monthly Payroll", "write", doc=doc, throw=True)
	workbook_url = file_url or doc.employee_setup_workbook
	if not workbook_url:
		frappe.throw(_("Attach the completed employee setup workbook first.<br>أرفق ملف إعداد الموظفين المكتمل أولاً."))

	doc.db_set("employee_setup_workbook", workbook_url)
	rows = _extract_employee_setup_rows(_get_attached_file_content(workbook_url))
	created, skipped = _import_employee_setup_rows(doc.company, rows)
	_add_payroll_audit_comment(
		doc,
		_("Imported employee setup workbook {0}. Created employees: {1}. Skipped rows: {2}.").format(
			workbook_url,
			len(created),
			len(skipped),
		),
	)
	return {"created_count": len(created), "skipped": skipped, "created_employees": created}


@frappe.whitelist(methods=["POST"])
def autofill_employee_setup_workbook_names(doc_name: str, file_url: str | None = None):
	"""تعبئة حقول الاسم تلقائياً في ملف إعداد الموظفين من اسم الموظف القادم من ملف الرواتب."""
	doc = frappe.get_doc("Saudi Monthly Payroll", doc_name)
	frappe.has_permission("Saudi Monthly Payroll", "write", doc=doc, throw=True)
	workbook_url = file_url or doc.employee_setup_workbook
	if not workbook_url:
		frappe.throw(_("Attach the employee setup workbook first.<br>أرفق ملف إعداد الموظفين أولاً."))

	rows = _extract_employee_setup_rows(_get_attached_file_content(workbook_url))
	autofilled_rows, updated_count = _autofill_employee_setup_names(rows)
	file_name = f"employee-setup-autofilled-{doc.name}.xlsx"
	file_doc = save_file(
		file_name,
		make_xlsx(_build_employee_setup_workbook_rows(autofilled_rows), "Employee Setup").getvalue(),
		doc.doctype,
		doc.name,
		is_private=1,
	)
	doc.db_set("employee_setup_workbook", file_doc.file_url)
	return {
		"file_url": file_doc.file_url,
		"file_name": file_doc.file_name,
		"updated_count": updated_count,
	}


@frappe.whitelist(methods=["POST"])
def create_basic_employees_from_payroll(
	doc_name: str,
	default_gender: str,
	default_date_of_birth,
	default_date_of_joining=None,
	default_status: str = "Active",
):
	"""Create placeholder Employee records for imported payroll rows that are not linked yet."""
	doc = frappe.get_doc("Saudi Monthly Payroll", doc_name)
	frappe.has_permission("Saudi Monthly Payroll", "write", doc=doc, throw=True)
	defaults = _normalize_basic_employee_creation_defaults(
		default_gender,
		default_date_of_birth,
		default_date_of_joining or doc.posting_date,
		default_status,
	)
	assert_doctype_permissions("Employee", "create")
	created, linked, skipped = _create_basic_employees_for_payroll(doc, defaults)
	enriched_count = _sync_linked_employee_master_fields_from_payroll(doc, set(created))
	doc.save()
	_add_payroll_audit_comment(
		doc,
		_("Created {0} placeholder employees from payroll. Linked existing rows: {1}. Skipped rows: {2}. Enriched employee masters: {3}.").format(
			len(created),
			linked,
			len(skipped),
			enriched_count,
		),
	)

	remaining_unlinked = sum(1 for row in doc.employees if not cstr(row.employee or "").strip())
	return {
		"created_count": len(created),
		"linked_count": linked,
		"enriched_employee_count": enriched_count,
		"created_employees": created,
		"skipped": skipped,
		"remaining_unlinked_rows": remaining_unlinked,
	}


@frappe.whitelist(methods=["POST"])
def sync_linked_employee_master_fields(doc_name: str):
	"""Backfill safe Employee master fields from linked payroll rows."""
	doc = frappe.get_doc("Saudi Monthly Payroll", doc_name)
	frappe.has_permission("Saudi Monthly Payroll", "write", doc=doc, throw=True)
	assert_doctype_permissions("Employee", "write")
	updated_count = _sync_linked_employee_master_fields_from_payroll(doc)
	if updated_count:
		doc.save()
		_add_payroll_audit_comment(
			doc,
			_("Backfilled safe Employee master fields from linked payroll rows: {0}.").format(updated_count),
		)
	return {"updated_count": updated_count}


@frappe.whitelist(methods=["POST"])
def delete_draft_payroll(doc_name: str):
	"""Delete a draft payroll document using write access plus explicit safety checks."""
	doc = frappe.get_doc("Saudi Monthly Payroll", doc_name)
	frappe.has_permission("Saudi Monthly Payroll", "write", doc=doc, throw=True)

	if cint(doc.docstatus) != 0:
		frappe.throw(
			_("Only draft payroll documents can be deleted.<br>يمكن حذف مسير الرواتب وهو في وضع المسودة فقط."),
			title=_("Draft Only / المسودة فقط"),
		)

	if cstr(getattr(doc, "payroll_journal_entry", "") or "").strip():
		frappe.throw(
			_("Payroll documents linked to a Journal Entry cannot be deleted.<br>لا يمكن حذف مسير رواتب مرتبط بقيد يومي."),
			title=_("Linked Journal Entry / قيد يومي مرتبط"),
		)

	if frappe.db.count("Employee Loan Installment", {"payroll_reference": doc.name}):
		frappe.throw(
			_("Payroll documents linked to loan installments cannot be deleted.<br>لا يمكن حذف مسير رواتب مرتبط بأقساط قروض."),
			title=_("Linked Loan Installments / أقساط مرتبطة"),
		)

	frappe.delete_doc("Saudi Monthly Payroll", doc.name, ignore_permissions=True)
	return {"deleted": True, "name": doc_name}


def _auto_create_missing_employees_for_import(doc) -> dict:
	remaining_unlinked = sum(1 for row in doc.employees if not cstr(row.employee or "").strip())
	if not cint(getattr(doc, "auto_create_missing_employees", 0)):
		return {
			"enabled": False,
			"created_count": 0,
			"linked_count": 0,
			"created_employees": [],
			"skipped": [],
			"remaining_unlinked_rows": remaining_unlinked,
		}

	try:
		assert_doctype_permissions("Employee", "create")
	except frappe.PermissionError:
		return {
			"enabled": True,
			"created_count": 0,
			"linked_count": 0,
			"created_employees": [],
			"skipped": [
				_(
					"Automatic employee creation is enabled, but you do not have permission to create Employee records. "
					"The payroll rows were imported and remain unlinked until an authorized user creates the employee masters.<br>"
					"تفعيل إنشاء الموظفين التلقائي موجود، لكن لا تملك صلاحية إنشاء سجلات Employee. "
					"تم استيراد صفوف الرواتب وستبقى غير مرتبطة حتى يقوم مستخدم مخول بإنشاء سجلات الموظفين الأساسية."
				)
			],
			"remaining_unlinked_rows": remaining_unlinked,
		}

	defaults = _normalize_basic_employee_creation_defaults(
		cstr(getattr(doc, "auto_create_default_gender", None) or "Prefer not to say").strip() or "Prefer not to say",
		getattr(doc, "auto_create_default_date_of_birth", None) or "1990-01-01",
		getattr(doc, "auto_create_default_date_of_joining", None) or doc.posting_date,
		"Active",
	)
	created, linked, skipped = _create_basic_employees_for_payroll(doc, defaults)
	remaining_unlinked = sum(1 for row in doc.employees if not cstr(row.employee or "").strip())
	return {
		"enabled": True,
		"created_count": len(created),
		"linked_count": linked,
		"created_employees": created,
		"skipped": skipped,
		"remaining_unlinked_rows": remaining_unlinked,
	}


@frappe.whitelist(methods=["POST"])
def create_journal_entry_from_payroll(doc_name: str):
	"""
	إنشاء قيد يومي مباشر من بيانات Saudi Monthly Payroll
	بدلاً من الاعتماد على Payroll Entry خارجي.
	يُستدعى من زر "Create Journal Entry".
	"""
	import calendar as _cal
	doc = frappe.get_doc("Saudi Monthly Payroll", doc_name)
	frappe.has_permission("Saudi Monthly Payroll", "write", doc=doc, throw=True)

	if doc.payroll_journal_entry:
		frappe.throw(
			_(f"Journal Entry already created: {doc.payroll_journal_entry}<br>"
			  f"القيد اليومي موجود بالفعل: {doc.payroll_journal_entry}"),
			title=_("Already Created / موجودة مسبقاً"),
		)

	if not doc.employees:
		frappe.throw(
			_("No employees in the payroll. Please fetch employees first.<br>"
			  "لا يوجد موظفون. الرجاء جلب الموظفين أولاً."),
			title=_("No Employees / لا يوجد موظفون"),
		)

	company = doc.company
	month_num = _month_name_to_num(doc.month)
	last_day = _cal.monthrange(int(doc.year), month_num)[1]
	posting_date = f"{doc.year}-{month_num:02d}-{last_day:02d}"

	# ── حسابات الإجمالي ─────────────────────────────────────────────────────
	total_gosi = flt(doc.total_gosi_deductions)
	total_gosi_company_paid = flt(getattr(doc, "total_gosi_company_paid", 0.0))
	total_loan = flt(doc.total_loan_deductions)
	total_net = flt(doc.total_net_payable)

	# ── الحسابات المحاسبية ───────────────────────────────────────────────────
	company_accounts = frappe.get_all(
		"Account",
		filters={"company": company, "is_group": 0},
		fields=["name", "account_name", "account_type", "root_type"],
	)
	expense_account = _find_company_account(company_accounts, root_type="Expense", name_terms=("salary",)) or _find_company_account(company_accounts, root_type="Expense")
	payable_account = _get_payroll_payable_account(company, accounts=company_accounts)
	gosi_payable_account = _find_company_account(company_accounts, root_type="Liability", name_terms=("gosi",)) or payable_account
	gosi_expense_account = _find_company_account(company_accounts, root_type="Expense", name_terms=("gosi",)) or _find_company_account(company_accounts, root_type="Expense", name_terms=("insurance",)) or expense_account
	loan_receivable_account = _find_company_account(company_accounts, root_type="Asset", name_terms=("loan",)) or _find_company_account(company_accounts, account_type="Receivable")

	if not expense_account or not payable_account:
		frappe.throw(
			_("Could not find Salary expense/payable accounts. "
			  "Please configure them in the Chart of Accounts.<br>"
			  "تعذّر إيجاد حسابات الرواتب. يرجى إعداد شجرة الحسابات."),
			title=_("Account Not Found / حساب غير موجود"),
		)

	# ── بناء قيود الحساب ────────────────────────────────────────────────────
	# Dr. Salary Expense    → إجمالي الرواتب
	# Cr. GOSI Payable      → اشتراكات GOSI للموظف
	# Cr. Salary Payable    → صافي المستحق للموظفين
	accounts = [
	]
	company_cost_center = _get_company_default_cost_center(company)
	accounts.extend(_build_payroll_expense_account_rows(doc, expense_account, company_cost_center))
	if total_gosi > 0:
		accounts.append({
			"account": gosi_payable_account,
			"credit_in_account_currency": total_gosi,
			"cost_center": company_cost_center,
		})
	# حصة الموظف التي تحمّلتها الشركة: مصروف إضافي على الشركة وتلتزم به لـ GOSI
	if total_gosi_company_paid > 0:
		accounts.append({
			"account": gosi_expense_account,
			"debit_in_account_currency": total_gosi_company_paid,
			"cost_center": company_cost_center,
		})
		accounts.append({
			"account": gosi_payable_account,
			"credit_in_account_currency": total_gosi_company_paid,
			"cost_center": company_cost_center,
		})
	if total_loan > 0 and loan_receivable_account:
		accounts.append({
			"account": loan_receivable_account,
			"credit_in_account_currency": total_loan,
			"cost_center": company_cost_center,
		})
	accounts.append({
		"account": payable_account,
		"credit_in_account_currency": total_net,
		"cost_center": company_cost_center,
	})
	accounts = _merge_journal_entry_accounts(accounts)

	je = frappe.get_doc({
		"doctype": "Journal Entry",
		"voucher_type": "Journal Entry",
		"company": company,
		"posting_date": posting_date,
		"user_remark": (
			f"Monthly Payroll — {doc.month} {doc.year} — "
			f"{doc.total_employees} employees — Net: {total_net:,.2f} SAR"
		),
		"accounts": accounts,
	})
	assert_doctype_permissions("Journal Entry", ("create", "submit"))
	je.insert()
	je.submit()

	doc.db_set("payroll_journal_entry", je.name)
	doc.db_set("status", "Completed / مكتمل")

	frappe.msgprint(
		_(f"Journal Entry <b>{je.name}</b> created for {doc.month} {doc.year} payroll.<br>"
		  f"تم إنشاء القيد اليومي <b>{je.name}</b> لرواتب {doc.month} {doc.year}."),
		title=_("Journal Entry Created / تم إنشاء القيد"),
		indicator="green",
	)
	return je.name


def _get_payroll_payable_account(company: str, accounts: list[dict] | None = None) -> str | None:
	accounts = accounts or frappe.get_all(
		"Account",
		filters={"company": company, "root_type": "Liability", "is_group": 0},
		fields=["name", "account_name", "account_type", "root_type"],
	)
	accounts = [
		account for account in accounts
		if cstr(account.get("root_type") or "liability").strip().lower() == "liability"
	]

	def rank(account: dict):
		name = cstr(account.get("account_name") or account.get("name") or "").strip().lower()
		account_type = cstr(account.get("account_type") or "").strip().lower()

		if "payroll payable" in name:
			return (0, name)
		if "salary payable" in name:
			return (1, name)
		if "payroll" in name and account_type != "payable":
			return (2, name)
		if "salary" in name and account_type != "payable":
			return (3, name)
		if "payable" in name and account_type != "payable":
			return (4, name)
		return (99, name)

	preferred = [account for account in accounts if rank(account)[0] < 99]
	if preferred:
		preferred.sort(key=rank)
		return preferred[0]["name"]

	payable_accounts = [account for account in accounts if cstr(account.get("account_type") or "").strip().lower() == "payable"]
	if payable_accounts:
		frappe.throw(
			_(
				"Could not find a payroll payable liability account. Generic payable accounts require Party details. "
				"Please configure an account such as Payroll Payable or Salary Payable.<br>"
				"تعذّر العثور على حساب التزامات مناسب للرواتب. حسابات الدائنين العامة تتطلب طرفاً محاسبياً، لذا يرجى إعداد حساب مثل Payroll Payable أو Salary Payable."
			),
			title=_("Payroll Payable Account Missing / حساب رواتب دائن غير موجود"),
		)

	return None


def _find_company_account(accounts: list[dict], root_type: str | None = None, account_type: str | None = None, name_terms: tuple[str, ...] = ()) -> str | None:
	for account in accounts:
		account_root_type = cstr(account.get("root_type") or "").strip().lower()
		account_account_type = cstr(account.get("account_type") or "").strip().lower()
		account_name = cstr(account.get("account_name") or account.get("name") or "").strip().lower()
		if root_type and account_root_type != root_type.lower():
			continue
		if account_type and account_account_type != account_type.lower():
			continue
		if name_terms and not any(term.lower() in account_name for term in name_terms):
			continue
		return account.get("name")
	return None


def _get_company_default_cost_center(company: str) -> str:
	company_name = cstr(company or "").strip()
	if not company_name:
		return ""

	default_cost_center = cstr(frappe.db.get_value("Company", company_name, "cost_center") or "").strip()
	resolved_default = _get_postable_cost_center(default_cost_center)
	if resolved_default:
		return resolved_default

	company_cost_centers = frappe.get_all(
		"Cost Center",
		filters={"company": company_name, "is_group": 0},
		fields=["name"],
		order_by="lft asc",
		limit=1,
	)
	return company_cost_centers[0]["name"] if company_cost_centers else ""


def _get_company_root_cost_center(company: str) -> str:
	company_name = cstr(company or "").strip()
	if not company_name:
		return ""

	root_row = frappe.get_all(
		"Cost Center",
		filters={"company": company_name, "is_group": 1},
		fields=["name"],
		order_by="lft asc",
		limit=1,
	)
	return root_row[0]["name"] if root_row else ""


def _get_postable_cost_center(cost_center: str, company: str = "") -> str:
	name = cstr(cost_center or "").strip()
	if not name:
		return ""
	if not frappe.db.exists("Cost Center", name) and company:
		name = cstr(frappe.db.get_value("Cost Center", {"company": company, "cost_center_name": name}, "name") or "").strip()
	if not name or not frappe.db.exists("Cost Center", name):
		return ""

	row = frappe.db.get_value("Cost Center", name, ["is_group", "lft", "rgt"], as_dict=True)
	if not row:
		return ""
	if not cint(row.is_group):
		return name

	child = frappe.get_all(
		"Cost Center",
		filters={
			"is_group": 0,
			"lft": [">", cint(row.lft or 0)],
			"rgt": ["<", cint(row.rgt or 0)],
		},
		fields=["name"],
		order_by="lft asc",
		limit=1,
	)
	return child[0]["name"] if child else ""


def _create_company_cost_center(company: str, cost_center_label: str) -> str:
	company_name = cstr(company or "").strip()
	label = cstr(cost_center_label or "").strip()
	if not company_name or not label:
		return ""

	existing = _get_postable_cost_center(label, company_name)
	if existing:
		return existing

	parent_cost_center = _get_company_root_cost_center(company_name)
	if not parent_cost_center:
		return ""

	cost_center = frappe.get_doc({
		"doctype": "Cost Center",
		"cost_center_name": label,
		"company": company_name,
		"parent_cost_center": parent_cost_center,
		"is_group": 0,
	})
	try:
		cost_center.insert(ignore_permissions=True)
	except frappe.DuplicateEntryError:
		# Another import/test may have created the ERPNext-generated name
		# between the lookup above and the insert. Reuse it when it belongs
		# to the same company instead of failing an otherwise valid import.
		existing_name = cstr(cost_center.name or "").strip()
		if not existing_name or frappe.db.get_value("Cost Center", existing_name, "company") != company_name:
			raise
		return _get_postable_cost_center(existing_name, company_name) or existing_name
	return cost_center.name


def _resolve_cost_center_link(value, company: str) -> str:
	postable_cost_center = _get_postable_cost_center(value, company)
	if postable_cost_center:
		return postable_cost_center

	created_cost_center = _create_company_cost_center(company, value)
	if created_cost_center:
		return created_cost_center

	return _get_company_default_cost_center(company)


def _build_payroll_expense_account_rows(doc, expense_account: str, default_cost_center: str) -> list[dict]:
	grouped_amounts = {}
	ordered_cost_centers = []

	for row in doc.employees:
		row_salary_cost = round(
			flt(row.gross_salary)
			+ flt(row.overtime_addition)
			- flt(row.sick_leave_deduction)
			- flt(getattr(row, "absence_deduction", 0.0))
			- flt(getattr(row, "late_deduction", 0.0))
			- flt(getattr(row, "penalty_deduction", 0.0))
			- flt(getattr(row, "other_deductions", 0.0)),
			2,
		)
		if not row_salary_cost:
			continue

		cost_center = _resolve_cost_center_link(getattr(row, "cost_center", None), doc.company) or default_cost_center
		if cost_center not in grouped_amounts:
			grouped_amounts[cost_center] = 0.0
			ordered_cost_centers.append(cost_center)
		grouped_amounts[cost_center] += row_salary_cost

	accounts = []
	for cost_center in ordered_cost_centers:
		accounts.append({
			"account": expense_account,
			"debit_in_account_currency": round(grouped_amounts[cost_center], 2),
			"cost_center": cost_center,
		})

	if not accounts:
		accounts.append({
			"account": expense_account,
			"debit_in_account_currency": 0.0,
			"cost_center": default_cost_center,
		})

	return accounts


def _build_legacy_payroll_import_template_workbook(doc) -> BytesIO:
	workbook = Workbook()
	instructions_sheet = workbook.active
	instructions_sheet.title = "Instructions"
	instructions_sheet.sheet_view.rightToLeft = True
	example_sheet = workbook.create_sheet("Example")
	example_sheet.sheet_view.rightToLeft = True
	payload_sheet = workbook.create_sheet(PREFERRED_SOURCE_WORKBOOK_SHEETS[0])
	payload_sheet.sheet_view.rightToLeft = True
	lists_sheet = workbook.create_sheet("_Lists")
	lists_sheet.sheet_state = "hidden"

	title_fill = PatternFill(fill_type="solid", fgColor="D9EAF7")
	header_fill = PatternFill(fill_type="solid", fgColor="EAF2E3")
	required_fill = PatternFill(fill_type="solid", fgColor="FFF4CC")
	bold_font = Font(bold=True)
	wrapped_alignment = Alignment(wrap_text=True, vertical="top")

	instruction_rows = [
		["قالب رفع الرواتب", "استخدم هذا الملف لرفع الرواتب دفعة واحدة من شاشة مسير الرواتب الشهري السعودي."],
		["1", "املأ البيانات داخل ورقة كشف الرواتب فقط ولا تغير أسماء الأعمدة في الصف الأول."],
		["2", "الحقول الأهم لكل صف: الرقم الوظيفي، الاسم، مركز التكلفة، الأساسي، الإجمالي، إجمالي الخصم، وصافي الراتب."],
		["3", "إذا توفر الرقم الوظيفي للموظف فيجب إدخاله كما هو، ولا تعتمد على الاسم فقط إذا كان الرقم معروفاً."],
		["4", "إذا كان نفس الاسم يتكرر في أكثر من مركز تكلفة، كرر الموظف في أكثر من صف مع تغيير مركز التكلفة والقيم المالية لكل صف."],
		["5", "أي صف راتبه الأساسي أو صافي راتبه يساوي صفراً سيُعامل كإجازة وسيتم تجاهله عند الاستيراد."],
		["6", "صيغة مركز التكلفة في هذا القالب هي مركز التكلفة مباشرة. إذا رفعت ملفاً قديماً يستخدم الإدارة فسيتم التعامل معه أيضاً كمركز تكلفة."],
		["7", "لا تدمج الخلايا، ولا تضف صفوف ملاحظات داخل الجدول، واجعل حقول الرواتب أرقاماً فقط بدون نصوص أو رموز إضافية."],
		["8", f"اسم الشيت المطلوب للاستيراد: {PREFERRED_SOURCE_WORKBOOK_SHEETS[0]}"],
		["9", "الأعمدة الإلزامية في ورقة الإدخال ملوّنة، وبعض الحقول تحتوي قوائم منسدلة أو تحقق رقمي لتقليل الأخطاء قبل الرفع."],
		["10", "بعد تعبئة الملف، أرفقه في حقل ملف الرواتب المصدر ثم استخدم تحليل الملف أو التحقق من الملف قبل ضغط استيراد ملف الرواتب."],
	]

	for row_index, row in enumerate(instruction_rows, start=1):
		for column_index, value in enumerate(row, start=1):
			cell = instructions_sheet.cell(row=row_index, column=column_index, value=value)
			cell.alignment = wrapped_alignment
			if row_index == 1:
				cell.font = bold_font
				cell.fill = title_fill

	instructions_sheet.column_dimensions["A"].width = 18
	instructions_sheet.column_dimensions["B"].width = 110

	example_rows = _build_payroll_import_example_rows(doc.company)
	for column_index, header in enumerate(PAYROLL_IMPORT_TEMPLATE_HEADERS, start=1):
		example_cell = example_sheet.cell(row=1, column=column_index, value=header)
		example_cell.font = bold_font
		example_cell.fill = header_fill
		example_cell.alignment = Alignment(horizontal="center", vertical="center")
		example_sheet.column_dimensions[example_cell.column_letter].width = 18

		cell = payload_sheet.cell(row=1, column=column_index, value=header)
		cell.font = bold_font
		cell.fill = required_fill if header in _get_required_template_headers() else header_fill
		cell.alignment = Alignment(horizontal="center", vertical="center")
		payload_sheet.column_dimensions[cell.column_letter].width = 18

	for row_index, row_values in enumerate(example_rows, start=2):
		for column_index, value in enumerate(row_values, start=1):
			example_sheet.cell(row=row_index, column=column_index, value=value)

	example_sheet.freeze_panes = "A2"
	example_sheet.auto_filter.ref = f"A1:{example_sheet.cell(row=1, column=len(PAYROLL_IMPORT_TEMPLATE_HEADERS)).column_letter}{len(example_rows) + 1}"
	payload_sheet.freeze_panes = "A2"
	payload_sheet.auto_filter.ref = f"A1:{payload_sheet.cell(row=1, column=len(PAYROLL_IMPORT_TEMPLATE_HEADERS)).column_letter}1"
	_apply_payload_sheet_input_rules(lists_sheet, payload_sheet, doc.company, required_fill)

	output = BytesIO()
	workbook.save(output)
	output.seek(0)
	return output


def _build_payroll_import_template_workbook(_doc) -> BytesIO:
	"""Return the reviewed Arabic-first payroll workbook shipped with the app."""
	template_path = Path(
		frappe.get_app_path("saudi_hr", "public", "templates", "professional_payroll_import_template.xlsx")
	)
	if not template_path.is_file():
		frappe.throw(
			_("Professional payroll template is unavailable.<br>قالب الرواتب الاحترافي غير متاح حالياً."),
			title=_("Template Missing / القالب غير موجود"),
		)
	return BytesIO(template_path.read_bytes())


def _build_payroll_import_example_rows(company: str) -> list[list]:
	default_cost_center = _get_company_default_cost_center(company) or "Main"
	second_cost_center = _get_second_postable_cost_center(company, default_cost_center) or "فرع تجريبي - A"
	return [
		["1001", "موظف تجريبي", default_cost_center, "الرياض", "محاسب", "Bank", 3000, 500, 300, 200, 4000, 30, 0, 0, 0, 0, 300, 0, 200, 500, 3500, "1234567890", "GOSI-1001"],
		["1001", "موظف تجريبي", second_cost_center, "الرياض", "محاسب", "Bank", 1000, 0, 0, 0, 1000, 30, 0, 0, 0, 0, 100, 0, 0, 100, 900, "1234567890", "GOSI-1001"],
		["1002", "موظف تجريبي 2", default_cost_center, "جدة", "سائق", "Cash", 2500, 300, 200, 0, 3000, 30, 1, 100, 0, 0, 225, 150, 125, 350, 2800, "2234567890", "GOSI-1002"],
	]


def _build_simple_payroll_import_template_workbook(doc) -> BytesIO:
	workbook = Workbook()
	instructions_sheet = workbook.active
	instructions_sheet.title = "تعليمات"
	instructions_sheet.sheet_view.rightToLeft = True
	payload_sheet = workbook.create_sheet(PREFERRED_SOURCE_WORKBOOK_SHEETS[0])
	payload_sheet.sheet_view.rightToLeft = True
	lists_sheet = workbook.create_sheet("_Lists")
	lists_sheet.sheet_state = "hidden"

	title_fill = PatternFill(fill_type="solid", fgColor="D9EAF7")
	header_fill = PatternFill(fill_type="solid", fgColor="EAF2E3")
	required_fill = PatternFill(fill_type="solid", fgColor="FFF4CC")
	bold_font = Font(bold=True)
	wrapped_alignment = Alignment(wrap_text=True, vertical="top")

	instruction_rows = [
		["قالب رفع الرواتب المبسط", "هذا القالب مخصص للمستخدم النهائي. املأ فقط ورقة كشف الرواتب ثم ارفع الملف في النظام."],
		["1", "لا تغيّر أسماء الأعمدة في الصف الأول."],
		["2", "املأ الرقم الوظيفي متى ما كان موجوداً."],
		["3", "عند تكرار الاسم يجب تعبئة مركز التكلفة لكل صف."],
		["4", "أي صف راتبه أو صافي راتبه صفر سيُعتبر إجازة وسيتم تجاهله."],
		["5", "الخانات الملوّنة إلزامية، وبعض الأعمدة تحتوي قائمة اختيار أو تحقق رقمي."],
		["6", f"اسم ورقة الإدخال المطلوب: {PREFERRED_SOURCE_WORKBOOK_SHEETS[0]}"],
	]

	for row_index, row in enumerate(instruction_rows, start=1):
		for column_index, value in enumerate(row, start=1):
			cell = instructions_sheet.cell(row=row_index, column=column_index, value=value)
			cell.alignment = wrapped_alignment
			if row_index == 1:
				cell.font = bold_font
				cell.fill = title_fill

	instructions_sheet.column_dimensions["A"].width = 18
	instructions_sheet.column_dimensions["B"].width = 90

	for column_index, header in enumerate(PAYROLL_IMPORT_TEMPLATE_HEADERS, start=1):
		cell = payload_sheet.cell(row=1, column=column_index, value=header)
		cell.font = bold_font
		cell.fill = required_fill if header in _get_required_template_headers() else header_fill
		cell.alignment = Alignment(horizontal="center", vertical="center")
		payload_sheet.column_dimensions[cell.column_letter].width = 18

	payload_sheet.freeze_panes = "A2"
	payload_sheet.auto_filter.ref = f"A1:{payload_sheet.cell(row=1, column=len(PAYROLL_IMPORT_TEMPLATE_HEADERS)).column_letter}1"
	_apply_payload_sheet_input_rules(lists_sheet, payload_sheet, doc.company, required_fill)

	output = BytesIO()
	workbook.save(output)
	output.seek(0)
	return output


def _get_second_postable_cost_center(company: str, excluded_cost_center: str) -> str:
	rows = frappe.get_all(
		"Cost Center",
		filters={"company": company, "is_group": 0},
		fields=["name"],
		order_by="lft asc",
	)
	for row in rows:
		if row["name"] != excluded_cost_center:
			return row["name"]
	return ""


def _get_required_template_headers() -> set[str]:
	return {
		"الرقم الوظيفي",
		"الاسم",
		"مركز التكلفة",
		"الاساسي",
		"الاجمالي",
		"إجمالي الخصومات",
		"صافي الراتب",
	}


def _apply_payload_sheet_input_rules(lists_sheet, payload_sheet, company: str, required_fill: PatternFill) -> None:
	header_indexes = {
		header: index + 1 for index, header in enumerate(PAYROLL_IMPORT_TEMPLATE_HEADERS)
	}
	max_row = 500

	for header in _get_required_template_headers():
		column_index = header_indexes.get(header)
		if not column_index:
			continue
		for row_index in range(2, max_row + 1):
			payload_sheet.cell(row=row_index, column=column_index).fill = required_fill

	cost_centers = _get_payroll_template_cost_centers(company)
	for row_index, value in enumerate(cost_centers, start=1):
		lists_sheet.cell(row=row_index, column=1, value=value)

	if cost_centers:
		cost_center_column = payload_sheet.cell(row=1, column=header_indexes["مركز التكلفة"]).column_letter
		cost_center_validation = DataValidation(
			type="list",
			formula1=f"'_Lists'!$A$1:$A${len(cost_centers)}",
			allow_blank=False,
		)
		cost_center_validation.promptTitle = "Cost Center"
		cost_center_validation.prompt = "اختر مركز تكلفة من القائمة المعتمدة."
		cost_center_validation.errorTitle = "Invalid Cost Center"
		cost_center_validation.error = "اختر مركز تكلفة صالحاً من القائمة أو نزّل القالب مجدداً بعد اختيار الشركة الصحيحة."
		payload_sheet.add_data_validation(cost_center_validation)
		cost_center_validation.add(f"{cost_center_column}2:{cost_center_column}{max_row}")

	salary_mode_column = payload_sheet.cell(row=1, column=header_indexes["بنك / كاش"]).column_letter
	salary_mode_validation = DataValidation(
		type="list",
		formula1='"Bank,Cash,Mudad,mudad,MudadMK,mudadmk,Oasis"',
		allow_blank=True,
	)
	salary_mode_validation.promptTitle = "Salary Mode"
	salary_mode_validation.prompt = "اختر طريقة الصرف من القائمة إن وجدت."
	salary_mode_validation.errorTitle = "Invalid Salary Mode"
	salary_mode_validation.error = "طريقة الصرف يجب أن تكون قيمة معروفة من القائمة."
	payload_sheet.add_data_validation(salary_mode_validation)
	salary_mode_validation.add(f"{salary_mode_column}2:{salary_mode_column}{max_row}")

	for header in [
		"الاساسي",
		"بدل السكن",
		"بدل المواصلات",
		"بدلات اخرى",
		"الاجمالي",
		"ايام العمل",
		"ايام الغياب",
		"خصم الغياب",
		"ساعات التأخير",
		"خصم التأخير",
		"خصم الجزاءات",
		"خصم التأمينات",
		"الإضافي",
		"خصم السلف والاستقطاعات",
		"خصومات أخرى",
		"إجمالي الخصومات",
		"صافي الراتب",
	]:
		column_letter = payload_sheet.cell(row=1, column=header_indexes[header]).column_letter
		numeric_validation = DataValidation(
			type="decimal",
			operator="greaterThanOrEqual",
			formula1="0",
			allow_blank=True,
		)
		numeric_validation.promptTitle = "Numbers Only"
		numeric_validation.prompt = "أدخل أرقاماً فقط بدون نصوص أو رموز إضافية."
		numeric_validation.errorTitle = "Invalid Number"
		numeric_validation.error = "هذه الخانة تقبل أرقاماً غير سالبة فقط."
		payload_sheet.add_data_validation(numeric_validation)
		numeric_validation.add(f"{column_letter}2:{column_letter}{max_row}")


def _get_payroll_template_cost_centers(company: str) -> list[str]:
	rows = frappe.get_all(
		"Cost Center",
		filters={"company": company, "is_group": 0},
		pluck="name",
		order_by="lft asc",
	)
	return rows[:500]


def _merge_journal_entry_accounts(accounts: list[dict]) -> list[dict]:
	merged = {}
	ordered_keys = []

	for row in accounts:
		key = (
			cstr(row.get("account") or "").strip(),
			cstr(row.get("cost_center") or "").strip(),
			cstr(row.get("party_type") or "").strip(),
			cstr(row.get("party") or "").strip(),
		)
		if key not in merged:
			merged[key] = {
				"account": row.get("account"),
				"cost_center": row.get("cost_center"),
				"party_type": row.get("party_type"),
				"party": row.get("party"),
				"debit_in_account_currency": 0.0,
				"credit_in_account_currency": 0.0,
			}
			ordered_keys.append(key)

		merged[key]["debit_in_account_currency"] += flt(row.get("debit_in_account_currency"))
		merged[key]["credit_in_account_currency"] += flt(row.get("credit_in_account_currency"))

	return [merged[key] for key in ordered_keys]


# ─── Private Helpers ────────────────────────────────────────────────────────────

def _resolve_employee_nationality(emp: dict, contract_map: dict | None = None) -> str:
	"""جنسية الموظف لتحديد نسبة التأمينات: سجل الموظف أولاً ثم عقد العمل.

	يُفضّل custom_nationality ثم nationality القادمة في صف الموظف، ثم يُستعلم
	عن سجل الموظف، وأخيراً عقد العمل كاحتياطي.
	"""
	fallback = (contract_map or {}).get(emp.get("name")) or ""
	for key in ("custom_nationality", "nationality"):
		value = (emp.get(key) or "").strip()
		if value:
			return value
	if emp.get("name"):
		return get_employee_gosi_nationality(emp["name"], fallback=fallback)
	return fallback


def _calculate_employee_gosi(
	employee: str,
	nationality: str,
	basic,
	housing,
	transport,
	other,
	as_on_date,
	payable_days=None,
) -> dict:
	"""احتساب اشتراك التأمينات للموظف مع دعم تحمّل الشركة والتقريب لريال كامل.

	- الوعاء: الأساسي + بدل السكن (راجع get_gosi_base) من الأجر الشهري الكامل،
	  فيُطبَّق الحد الأعلى للوعاء على الشهر ثم يُحتسب الاشتراك بنسبة أيام
	  الاستحقاق عند الالتحاق أو المغادرة خلال الفترة.
	- النسبة: نسبة الموظف من الإعدادات أو المخصّصة على سجله.
	- إذا كانت الشركة تتحمّل الاشتراك: لا يُخصم من الأجر وتُسجَّل الحصة.
	"""
	settings = frappe.get_single("Saudi HR Settings")
	include_total_salary = cint(getattr(settings, "gosi_base_on_total_salary", 0))
	extra_allowances = flt(transport) + flt(other)
	gosi_base = get_gosi_base(basic, housing, include_total_salary, extra_allowances)
	gosi_rate = flt(
		get_gosi_rates(nationality, employee=employee, as_on_date=as_on_date).get("employee_rate")
	)
	share = flt(payable_days) / PAYROLL_MONTH_DAYS if payable_days else 1.0
	computed = round_gosi_amount(gosi_base * gosi_rate / 100 * share)
	company_paid = is_gosi_company_paid(employee)
	return {
		"rate": gosi_rate,
		"base": gosi_base,
		"deduction": 0.0 if company_paid else computed,
		"company_paid": company_paid,
		"company_paid_amount": computed if company_paid else 0.0,
	}


def _build_employee_row(emp: dict, month: str, year: int) -> dict:
	"""بناء بيانات صف الموظف الواحد في الجدول الفرعي."""
	salary = get_employee_salary_components(emp["name"])
	basic = salary["basic_salary"]
	assert_positive_basic_salary(emp.get("employee_name") or emp["name"], basic, _("building payroll row / تجهيز صف الراتب"))
	housing = salary["housing_allowance"]
	transport = salary["transport_allowance"]
	other = salary["other_allowances"]

	gross = round(basic + housing + transport + other, 2)

	# اقتطاع GOSI للموظف
	nationality = _resolve_employee_nationality(emp)
	month_num = _month_name_to_num(month)
	gosi = _calculate_employee_gosi(
		emp["name"], nationality, basic, housing, transport, other, f"{int(year)}-{month_num:02d}-01"
	)
	gosi_deduction = gosi["deduction"]
	gosi_company_paid = gosi["company_paid"]
	gosi_company_paid_amount = gosi["company_paid_amount"]

	# خصم الإجازة المرضية (إن وجدت في الشهر الحالي)
	month_start = f"{year}-{month_num:02d}-01"
	import calendar
	last_day = calendar.monthrange(int(year), month_num)[1]
	month_end = f"{year}-{month_num:02d}-{last_day:02d}"

	sick_rows = frappe.get_all(
		"Saudi Sick Leave",
		filters={
			"employee": emp["name"],
			"docstatus": 1,
		},
		fields=["leave_pay_amount", "daily_salary", "total_days", "pay_rate", "from_date", "to_date"],
	)
	month_filtered_sick_rows = [
		sr for sr in sick_rows
		if getdate(sr.from_date) <= getdate(month_end) and getdate(sr.to_date) >= getdate(month_start)
	]
	sick_deduction = calculate_prorated_sick_leave_deduction(month_filtered_sick_rows, month_start, month_end, round(basic / 30, 2))

	# إضافة العمل الإضافي المعتمد في الشهر
	ot_rows = frappe.get_all(
		"Overtime Request",
		filters={
			"employee": emp["name"],
			"docstatus": 1,
			"date": ["between", [month_start, month_end]],
		},
		fields=["overtime_amount", "approval_status"],
	)
	overtime = round(sum(flt(r.overtime_amount) for r in ot_rows if text_matches_tokens(r.approval_status, "approved", "موافق")), 2)
	loan_info = get_due_loan_deduction(emp["name"], month_num, int(year))
	loan_deduction = round(flt(loan_info.get("loan_deduction")), 2)
	total_deductions = round(gosi_deduction + sick_deduction + loan_deduction, 2)

	net = round(gross + overtime - total_deductions, 2)

	return {
		"employee": emp["name"],
		"employee_name": emp.get("employee_name", ""),
		"department": emp.get("department", ""),
		"cost_center": _get_company_default_cost_center(emp.get("company") or ""),
		"nationality": nationality,
		"payroll_employee_id": _employee_number(emp),
		"work_location": "",
		"designation": emp.get("designation") or "",
		"salary_mode": "",
		"gosi_registration": "",
		"working_days": 0.0,
		"absence_days": 0.0,
		"late_hours": 0.0,
		"basic_salary": basic,
		"housing_allowance": housing,
		"transport_allowance": transport,
		"other_allowances": other,
		"gross_salary": gross,
		"gosi_employee_deduction": gosi_deduction,
		"gosi_company_paid": gosi_company_paid,
		"gosi_company_paid_amount": gosi_company_paid_amount,
		"sick_leave_deduction": round(sick_deduction, 2),
		"loan_deduction": loan_deduction,
		"absence_deduction": 0.0,
		"late_deduction": 0.0,
		"penalty_deduction": 0.0,
		"advance_deduction": 0.0,
		"other_deductions": 0.0,
		"total_deductions": total_deductions,
		"overtime_addition": overtime,
		"loan_installments": ", ".join(loan_info.get("installment_names", [])),
		"net_salary": net,
	}


def _extract_source_workbook_rows(content: bytes) -> list[dict]:
	workbook = load_workbook(BytesIO(content), data_only=True, read_only=True)
	worksheet = _get_source_workbook_sheet(workbook)
	header_row_index, header_map = _find_source_header_row(worksheet)
	_assert_required_workbook_headers(header_map)
	rows = []

	for row_index, values in enumerate(
		worksheet.iter_rows(min_row=header_row_index + 1, values_only=True),
		start=header_row_index + 1,
	):
		payload = {
			fieldname: values[column_index] if column_index < len(values) else None
			for fieldname, column_index in header_map.items()
		}
		if _is_empty_source_row(payload):
			continue
		payload["source_row"] = row_index
		rows.append(payload)

	return rows


def _assert_required_workbook_headers(header_map: dict[str, int]) -> None:
	missing = []
	for fieldname, label in _required_workbook_field_labels().items():
		if fieldname not in header_map:
			missing.append(label)

	if "cost_center" not in header_map and "department" not in header_map:
		missing.append(_("Cost Center / مركز التكلفة"))

	if missing:
		frappe.throw(
			_(
				"The workbook is missing required columns: {0}. Please use the approved payroll import template.<br>"
				"ملف الرواتب لا يحتوي على الأعمدة الإلزامية التالية: {0}. يرجى استخدام قالب رفع الرواتب المعتمد."
			).format(", ".join(missing)),
			title=_("Missing Workbook Columns / أعمدة إلزامية مفقودة"),
		)


def _preview_payroll_workbook(company: str, workbook_url: str) -> dict:
	raw_rows = _extract_source_workbook_rows(_get_attached_file_content(workbook_url))
	import_rows, warnings = _map_workbook_rows_to_payroll(company, raw_rows)
	critical_warnings = _get_duplicate_name_without_cost_center_warnings(raw_rows)
	unmatched_rows = [warning for warning in warnings if "could not match employee" in warning]
	matched_fallbacks = [warning for warning in warnings if "matched employee" in warning]
	unmatched_details = _collect_unmatched_workbook_rows(company, raw_rows)
	company_employee_count = frappe.db.count("Employee", {"company": company})

	return {
		"total_rows": len(raw_rows),
		"importable_rows": len(import_rows),
		"unmatched_rows": len(unmatched_rows),
		"company_employee_count": company_employee_count,
		"sample_unmatched": unmatched_rows[:10],
		"sample_matched": matched_fallbacks[:10],
		"critical_warning_count": len(critical_warnings),
		"critical_warnings": critical_warnings,
		"unmatched_details": unmatched_details,
		"warnings": warnings,
		"import_rows": import_rows,
	}


def _validate_payroll_workbook_rows(company: str, raw_rows: list[dict]) -> dict:
	lookup = _get_company_employee_lookup(company)
	errors = []
	warnings = []
	critical_warnings = _get_duplicate_name_without_cost_center_warnings(raw_rows)
	would_create_cost_centers = []
	duplicate_keys = {}
	required_fields = _required_workbook_field_labels()

	for raw in raw_rows:
		row_label = raw.get("source_row") or "?"
		if _is_zero_salary_leave_row(raw):
			warnings.append(_("الصف {0}: تم تجاهل الموظف لأن صافي الراتب في الملف صفر ويُعامل كإجازة.").format(row_label))
			continue

		missing_fields = []
		for fieldname, label in required_fields.items():
			if _is_blank(raw.get(fieldname)):
				missing_fields.append(label)
		if _is_blank(raw.get("cost_center")) and _is_blank(raw.get("department")):
			missing_fields.append(_("Cost Center / مركز التكلفة"))
		if missing_fields:
			errors.append(_("الصف {0}: توجد بيانات إلزامية ناقصة: {1}.").format(row_label, ", ".join(missing_fields)))

		cost_center_label = cstr(raw.get("cost_center") or raw.get("department") or "").strip()
		employee_key = cstr(raw.get("employee_id") or raw.get("employee_name") or "").strip().lower()
		duplicate_key = (employee_key, cost_center_label.lower())
		if employee_key and cost_center_label:
			if duplicate_key in duplicate_keys:
				errors.append(_("الصف {0}: الموظف مكرر على مركز التكلفة نفسه كما في الصف {1}.").format(row_label, duplicate_keys[duplicate_key]))
			else:
				duplicate_keys[duplicate_key] = row_label

		basic = _to_currency(raw.get("basic_salary"))
		raw_gross = _to_currency(raw.get("gross_salary"))
		total_deductions = _to_currency(raw.get("total_deductions"))
		overtime = _to_currency(raw.get("additions"))
		gosi = _to_currency(raw.get("gosi_deduction"))
		manual_deduction = _to_currency(raw.get("manual_deduction"))
		absence_value = _to_currency(raw.get("absence_value"))
		late_value = _to_currency(raw.get("late_value"))
		penalty_deduction = _to_currency(raw.get("penalty_deduction"))
		advance_deduction = _to_currency(raw.get("advance_deduction"))
		component_gross = round(
			basic
			+ _to_currency(raw.get("housing_allowance"))
			+ _to_currency(raw.get("transport_allowance"))
			+ _to_currency(raw.get("other_allowances")),
			2,
		)
		gross = _normalize_workbook_gross_salary(raw_gross, component_gross, overtime)
		net = _to_currency(raw.get("net_salary"))
		if basic < 0 or gross < 0 or total_deductions < 0 or net < 0:
			errors.append(_("الصف {0}: لا يمكن أن تحتوي قيم الرواتب أو الخصومات على أرقام سالبة.").format(row_label))

		calculated_deductions = total_deductions or round(
			gosi
			+ manual_deduction
			+ absence_value
			+ late_value
			+ penalty_deduction
			+ advance_deduction,
			2,
		)
		calculated_net = round(gross + overtime - calculated_deductions, 2)
		if not _is_blank(raw.get("net_salary")) and abs(net - calculated_net) > 0.01:
			errors.append(_("الصف {0}: صافي الراتب لا يطابق المعادلة المحاسبية. المدخل {1:.2f} والمتوقع {2:.2f}.").format(row_label, net, calculated_net))

		employee, matched_by = _match_workbook_employee_for_import(raw, lookup)
		if not employee:
			warnings.append(_("الصف {0}: الموظف {1} غير مرتبط حالياً بسجل Employee موجود داخل الشركة.").format(row_label, raw.get("employee_id") or raw.get("employee_name") or _("غير محدد")))
		elif matched_by != "employee_id":
			warnings.append(_("الصف {0}: تمت مطابقة الموظف باستخدام {1} بدلاً من الرقم الوظيفي.").format(row_label, matched_by))

		if cost_center_label and not _get_postable_cost_center(cost_center_label, company):
			would_create_cost_centers.append(cost_center_label)

	return {
		"total_rows": len(raw_rows),
		"error_count": len(errors),
		"warning_count": len(warnings),
		"critical_warning_count": len(critical_warnings),
		"errors": errors,
		"warnings": warnings,
		"critical_warnings": critical_warnings,
		"would_create_cost_centers": sorted({value for value in would_create_cost_centers if value}),
	}


def _collect_unmatched_workbook_rows(company: str, raw_rows: list[dict]) -> list[dict]:
	lookup = _get_company_employee_lookup(company)
	missing = []
	for raw in raw_rows:
		if _is_zero_salary_leave_row(raw):
			continue
		employee, _matched_by = _match_workbook_employee_for_import(raw, lookup)
		if employee:
			continue
		missing.append(raw)
	return missing


def _build_gap_report_rows(unmatched_rows: list[dict]) -> list[list]:
	rows = [[
		"source_row",
		"employee_id",
		"employee_name",
		"national_id",
		"department",
		"work_location",
		"designation",
		"gross_salary",
		"net_salary",
		"reason",
	]]

	for row in unmatched_rows:
		rows.append([
			row.get("source_row"),
			row.get("employee_id"),
			row.get("employee_name"),
			row.get("national_id"),
			row.get("department"),
			row.get("work_location"),
			row.get("designation"),
			row.get("gross_salary"),
			row.get("net_salary"),
			"No matching Employee record in selected company",
		])

	return rows


def _build_employee_setup_template_rows(company: str, unmatched_rows: list[dict]) -> list[list]:
	rows = [EMPLOYEE_SETUP_TEMPLATE_HEADERS]

	for row in unmatched_rows:
		payroll_employee_id = cstr(row.get("employee_id") or "").strip()
		first_name, middle_name, last_name = _split_payroll_employee_name(row.get("employee_name"))
		rows.append([
			row.get("source_row"),
			payroll_employee_id,
			row.get("employee_name"),
			row.get("national_id"),
			company,
			row.get("department"),
			row.get("designation"),
			payroll_employee_id,
			first_name,
			middle_name,
			last_name,
			"",
			"",
			"",
			"Active",
			"Fill the required HR fields before import",
		])

	return rows


def _extract_employee_setup_rows(content: bytes) -> list[dict]:
	workbook = load_workbook(BytesIO(content), data_only=True, read_only=True)
	worksheet = workbook["Employee Setup"] if "Employee Setup" in workbook.sheetnames else workbook[workbook.sheetnames[0]]
	rows = list(worksheet.iter_rows(values_only=True))
	if not rows:
		return []

	header_map = {
		_normalize_header_text(value): index
		for index, value in enumerate(rows[0])
		if _normalize_header_text(value)
	}
	missing_headers = [header for header in EMPLOYEE_SETUP_TEMPLATE_HEADERS if header not in header_map]
	if missing_headers:
		frappe.throw(
			_(
				"The employee setup workbook is missing required columns: {0}<br>"
				"ملف إعداد الموظفين ينقصه الأعمدة المطلوبة: {0}"
			).format(", ".join(missing_headers))
		)

	payloads = []
	for row_values in rows[1:]:
		payload = {
			header: row_values[column_index] if column_index < len(row_values) else None
			for header, column_index in header_map.items()
			if header in EMPLOYEE_SETUP_TEMPLATE_HEADERS
		}
		if _is_empty_employee_setup_row(payload):
			continue
		payloads.append(payload)

	return payloads


def _build_employee_setup_workbook_rows(rows: list[dict]) -> list[list]:
	output = [EMPLOYEE_SETUP_TEMPLATE_HEADERS]
	for row in rows:
		output.append([row.get(header) for header in EMPLOYEE_SETUP_TEMPLATE_HEADERS])
	return output


def _autofill_employee_setup_names(rows: list[dict]) -> tuple[list[dict], int]:
	updated = 0
	for row in rows:
		first_name, middle_name, last_name = _split_payroll_employee_name(row.get("payroll_employee_name"))
		row_updated = False
		if first_name and not cstr(row.get("first_name") or "").strip():
			row["first_name"] = first_name
			row_updated = True
		if middle_name and not cstr(row.get("middle_name") or "").strip():
			row["middle_name"] = middle_name
			row_updated = True
		if last_name and not cstr(row.get("last_name") or "").strip():
			row["last_name"] = last_name
			row_updated = True
		if row_updated:
			updated += 1
	return rows, updated


def _split_payroll_employee_name(value) -> tuple[str, str, str]:
	name = " ".join(cstr(value or "").replace("\n", " ").replace("\t", " ").split()).strip()
	if not name:
		return "", "", ""

	parts = [part for part in name.split(" ") if part]
	if len(parts) == 1:
		return parts[0], "", ""
	if len(parts) == 2:
		return parts[0], "", parts[1]
	return parts[0], " ".join(parts[1:-1]), parts[-1]


def _is_empty_employee_setup_row(payload: dict) -> bool:
	key_fields = [
		payload.get("employee_number") or payload.get("payroll_employee_id"),
		payload.get("payroll_employee_name"),
		payload.get("first_name"),
	]
	return all(_is_blank(value) for value in key_fields)


def _import_employee_setup_rows(company: str, rows: list[dict]) -> tuple[list[str], list[str]]:
	if not rows:
		frappe.throw(_("The employee setup workbook does not contain any rows.<br>ملف إعداد الموظفين لا يحتوي على أي صفوف."))

	prepared_rows = []
	skipped = []
	for row in rows:
		prepared = _prepare_employee_setup_row(company, row)
		if not prepared:
			skipped.append(
				_(
					"Row {0}: employee {1} already exists and was skipped."
				).format(row.get("source_row") or "?", row.get("employee_number") or row.get("payroll_employee_id") or row.get("payroll_employee_name") or "N/A")
			)
			continue
		prepared_rows.append(prepared)

	created = []
	savepoint = "saudi_hr_employee_setup_import"
	frappe.db.savepoint(savepoint)
	try:
		for payload in prepared_rows:
			employee = frappe.get_doc(payload)
			employee.insert()
			created.append(employee.name)
	except Exception:
		frappe.db.rollback(save_point=savepoint)
		raise
	else:
		frappe.db.release_savepoint(savepoint)

	return created, skipped


def _prepare_employee_setup_row(company: str, row: dict) -> dict | None:
	meta = frappe.get_meta("Employee")
	employee_number = cstr(row.get("employee_number") or row.get("payroll_employee_id") or "").strip()
	row_label = row.get("source_row") or "?"
	if not employee_number:
		frappe.throw(_("Row {0}: employee_number is required.<br>الصف {0}: الرقم الوظيفي مطلوب.").format(row_label))

	if frappe.db.exists("Employee", {"company": company, "employee_number": employee_number}):
		return None

	name_parts = _split_payroll_employee_name(row.get("payroll_employee_name"))
	first_name = cstr(row.get("first_name") or name_parts[0] or "").strip()
	middle_name = cstr(row.get("middle_name") or name_parts[1] or "").strip()
	last_name = cstr(row.get("last_name") or name_parts[2] or "").strip()
	gender = cstr(row.get("gender") or "").strip()
	status = cstr(row.get("status") or "Active").strip()
	if not first_name:
		frappe.throw(_("Row {0}: first_name is required.<br>الصف {0}: الاسم الأول مطلوب.").format(row_label))
	if not gender:
		frappe.throw(_("Row {0}: gender is required.<br>الصف {0}: الجنس مطلوب.").format(row_label))
	if frappe.db.exists("DocType", "Gender") and not frappe.db.exists("Gender", gender):
		frappe.throw(_("Row {0}: gender was not found.<br>الصف {0}: الجنس غير موجود.").format(row_label))

	try:
		date_of_birth = getdate(row.get("date_of_birth"))
	except Exception:
		frappe.throw(_("Row {0}: date_of_birth is invalid.<br>الصف {0}: تاريخ الميلاد غير صالح.").format(row_label))

	try:
		date_of_joining = getdate(row.get("date_of_joining"))
	except Exception:
		frappe.throw(_("Row {0}: date_of_joining is invalid.<br>الصف {0}: تاريخ المباشرة غير صالح.").format(row_label))

	today_date = getdate(today())
	if date_of_birth > today_date:
		frappe.throw(_("Row {0}: date_of_birth cannot be in the future.<br>الصف {0}: تاريخ الميلاد لا يمكن أن يكون في المستقبل.").format(row_label))
	if date_of_joining > today_date:
		frappe.throw(_("Row {0}: date_of_joining cannot be in the future.<br>الصف {0}: تاريخ المباشرة لا يمكن أن يكون في المستقبل.").format(row_label))
	if date_of_joining <= date_of_birth:
		frappe.throw(_("Row {0}: date_of_joining must be after date_of_birth.<br>الصف {0}: تاريخ المباشرة يجب أن يكون بعد تاريخ الميلاد.").format(row_label))

	payload = {
		"doctype": "Employee",
		"company": cstr(row.get("company") or company).strip() or company,
		"employee_number": employee_number,
		"first_name": first_name,
		"gender": gender,
		"date_of_birth": date_of_birth,
		"date_of_joining": date_of_joining,
		"status": status,
	}

	if payload["company"] != company:
		frappe.throw(
			_("Row {0}: company must match the payroll company {1}.<br>الصف {0}: يجب أن تطابق الشركة شركة كشف الرواتب {1}.").format(row_label, company)
		)

	for fieldname, value in (
		("middle_name", middle_name),
		("last_name", last_name),
		("department", cstr(row.get("department") or "").strip()),
		("designation", cstr(row.get("designation") or "").strip()),
	):
		if fieldname == "department" and value and not frappe.db.exists("Department", value):
			frappe.throw(_("Row {0}: department was not found.<br>الصف {0}: القسم غير موجود.").format(row_label))
		if fieldname == "designation" and value and not frappe.db.exists("Designation", value):
			frappe.throw(_("Row {0}: designation was not found.<br>الصف {0}: المسمى الوظيفي غير موجود.").format(row_label))
		if value and meta.has_field(fieldname):
			payload[fieldname] = value

	return payload


def _normalize_basic_employee_creation_defaults(
	default_gender: str,
	default_date_of_birth,
	default_date_of_joining,
	default_status: str,
) -> dict:
	gender = cstr(default_gender or "").strip()
	if not gender:
		frappe.throw(_("Default gender is required.<br>الجنس الافتراضي مطلوب."))
	if frappe.db.exists("DocType", "Gender") and not frappe.db.exists("Gender", gender):
		frappe.throw(_("Default gender was not found.<br>الجنس الافتراضي غير موجود."))

	try:
		date_of_birth = getdate(default_date_of_birth)
	except Exception:
		frappe.throw(_("Default date of birth is invalid.<br>تاريخ الميلاد الافتراضي غير صالح."))

	try:
		date_of_joining = getdate(default_date_of_joining)
	except Exception:
		frappe.throw(_("Default date of joining is invalid.<br>تاريخ المباشرة الافتراضي غير صالح."))

	today_date = getdate(today())
	if date_of_birth > today_date:
		frappe.throw(_("Default date of birth cannot be in the future.<br>تاريخ الميلاد الافتراضي لا يمكن أن يكون في المستقبل."))
	if date_of_joining > today_date:
		frappe.throw(_("Default date of joining cannot be in the future.<br>تاريخ المباشرة الافتراضي لا يمكن أن يكون في المستقبل."))
	if date_of_joining <= date_of_birth:
		frappe.throw(_("Default date of joining must be after date of birth.<br>تاريخ المباشرة الافتراضي يجب أن يكون بعد تاريخ الميلاد."))

	status = cstr(default_status or "Active").strip() or "Active"
	return {
		"gender": gender,
		"date_of_birth": date_of_birth,
		"date_of_joining": date_of_joining,
		"status": status,
	}


def _create_basic_employees_for_payroll(doc, defaults: dict) -> tuple[list[str], int, list[str]]:
	lookup = _get_company_employee_lookup(doc.company)
	group_lookup: dict[str, dict | None] = {}
	created = []
	linked = 0
	skipped = []
	savepoint = "saudi_hr_basic_employee_create"
	frappe.db.savepoint(savepoint)

	try:
		for row in doc.employees:
			if cstr(row.employee or "").strip():
				continue

			group_key = _get_payroll_row_duplicate_group_key(
				getattr(row, "payroll_employee_id", None),
				getattr(row, "employee_name", None),
				getattr(row, "nationality", None),
				getattr(row, "cost_center", None) or getattr(row, "workbook_department", None),
			)

			raw = {
				"employee_id": getattr(row, "payroll_employee_id", None),
				"employee_name": getattr(row, "employee_name", None),
			}
			employee, matched_by = _match_workbook_employee_for_import(raw, lookup)
			if employee and group_key and matched_by == "employee_name":
				grouped_employee = group_lookup.get(group_key)
				if grouped_employee:
					employee = grouped_employee
				elif group_lookup:
					employee = None
			if not employee and group_key:
				employee = group_lookup.get(group_key)
			if employee:
				_hydrate_payroll_row_from_employee(row, employee)
				_register_group_employee_alias(group_lookup, group_key, employee)
				linked += 1
				continue

			if not cstr(getattr(row, "payroll_employee_id", "") or "").strip() and not cstr(getattr(row, "employee_name", "") or "").strip():
				skipped.append(
					_("Row {0}: missing payroll employee id and employee name.").format(row.idx or "?")
				)
				continue

			payload = _build_basic_employee_payload_from_payroll_row(doc.company, row, defaults)
			_apply_blank_overrides_for_invalid_default_links("Employee", payload)
			employee_doc = frappe.get_doc(payload)
			_clear_invalid_default_link_values(employee_doc, payload)
			employee_doc.insert()

			employee_data = {
				"name": employee_doc.name,
				"employee_name": employee_doc.get("employee_name") or cstr(getattr(row, "employee_name", "") or "").strip(),
				"department": employee_doc.get("department") or "",
				"designation": employee_doc.get("designation") or "",
				"nationality": employee_doc.get("nationality") or "",
				"employee_number": employee_doc.get("employee_number") or payload.get("employee_number") or "",
			}

			for source, matched_by in (
				(employee_data.get("name"), "name"),
				(employee_data.get("employee_number"), "employee_id"),
				(employee_data.get("employee_name"), "employee_name"),
			):
				_merge_employee_lookup(lookup, employee_data, source, matched_by)
			_register_group_employee_alias(group_lookup, group_key, employee_data)

			_hydrate_payroll_row_from_employee(row, employee_data)
			created.append(employee_doc.name)
	except Exception:
		frappe.db.rollback(save_point=savepoint)
		raise
	else:
		frappe.db.release_savepoint(savepoint)

	return created, linked, skipped


def _sync_linked_employee_master_fields_from_payroll(doc, employee_names: set[str] | None = None) -> int:
	if employee_names is not None and not employee_names:
		return 0

	meta = frappe.get_meta("Employee")
	fields = ["name", "employee_number", "department"]
	if meta.has_field("designation"):
		fields.append("designation")
	if meta.has_field("nationality"):
		fields.append("nationality")

	employee_cache: dict[str, dict] = {}
	updated_count = 0

	for row in doc.employees:
		employee_name = cstr(getattr(row, "employee", "") or "").strip()
		if not employee_name:
			continue
		if employee_names is not None and employee_name not in employee_names:
			continue

		employee_data = employee_cache.get(employee_name)
		if employee_data is None:
			employee_data = frappe.db.get_value("Employee", employee_name, fields, as_dict=True) or {"name": employee_name}
			employee_cache[employee_name] = employee_data

		updates = {}
		if not cstr(employee_data.get("employee_number") or "").strip():
			payroll_employee_id = cstr(getattr(row, "payroll_employee_id", "") or "").strip()
			if payroll_employee_id:
				updates["employee_number"] = payroll_employee_id

		if not cstr(employee_data.get("department") or "").strip():
			department = _resolve_department_link(getattr(row, "department", None) or getattr(row, "workbook_department", None))
			if department:
				updates["department"] = department

		if meta.has_field("designation") and not cstr(employee_data.get("designation") or "").strip():
			designation = _resolve_designation_link(getattr(row, "designation", None))
			if designation:
				updates["designation"] = designation

		if meta.has_field("nationality") and not cstr(employee_data.get("nationality") or "").strip():
			nationality = cstr(getattr(row, "nationality", "") or "").strip()
			if nationality:
				updates["nationality"] = nationality

		if updates:
			frappe.db.set_value("Employee", employee_name, updates, update_modified=False)
			employee_data.update(updates)
			updated_count += 1

		if employee_data.get("department"):
			row.department = employee_data["department"]
		if employee_data.get("designation"):
			row.designation = employee_data["designation"]
		if employee_data.get("nationality"):
			row.nationality = employee_data["nationality"]

	return updated_count


def _get_payroll_row_duplicate_group_key(employee_id=None, employee_name=None, national_id=None, cost_center=None) -> str | None:
	full_name_key = _normalize_lookup_key(employee_name)
	if not full_name_key:
		return None
	cost_center_key = _normalize_lookup_key(cost_center)
	compact_name_key = _get_compact_person_name_lookup_key(employee_name) or full_name_key

	for candidate in (employee_id, national_id):
		candidate_keys = _candidate_lookup_keys(candidate, allow_related_key=True)
		if candidate_keys:
			if cost_center_key:
				return f"{compact_name_key}::{cost_center_key}::{candidate_keys[-1]}"
			return f"{compact_name_key}::{candidate_keys[-1]}"

	if cost_center_key:
		return f"{full_name_key}::{cost_center_key}"

	return None


def _register_group_employee_alias(group_lookup: dict[str, dict | None], group_key: str | None, employee: dict | None):
	if not group_key or not employee or not employee.get("name"):
		return

	existing = group_lookup.get(group_key)
	if existing and existing.get("name") != employee.get("name"):
		group_lookup[group_key] = None
		return

	group_lookup[group_key] = employee


def _apply_blank_overrides_for_invalid_default_links(doctype: str, payload: dict):
	meta = frappe.get_meta(doctype)
	for field in getattr(meta, "fields", []) or []:
		if getattr(field, "fieldtype", None) != "Link":
			continue
		fieldname = getattr(field, "fieldname", None)
		if not fieldname or fieldname in payload:
			continue

		default_value = cstr(getattr(field, "default", "") or "").strip()
		options = cstr(getattr(field, "options", "") or "").strip()
		if not default_value or not options:
			continue

		if not frappe.db.exists(options, default_value):
			payload[fieldname] = ""


def _clear_invalid_default_link_values(doc, payload: dict):
	doctype = getattr(doc, "doctype", None) or (payload or {}).get("doctype")
	if not doctype and not getattr(doc, "meta", None):
		return

	meta = getattr(doc, "meta", None) or frappe.get_meta(doctype)
	payload_fields = set((payload or {}).keys())

	for field in getattr(meta, "fields", []) or []:
		if getattr(field, "fieldtype", None) != "Link":
			continue
		if getattr(field, "fieldname", None) in payload_fields:
			continue

		default_value = cstr(getattr(field, "default", "") or "").strip()
		if not default_value:
			continue

		fieldname = field.fieldname
		current_value = cstr(doc.get(fieldname) or "").strip()
		if current_value != default_value:
			continue

		options = cstr(getattr(field, "options", "") or "").strip()
		if not options:
			continue

		if not frappe.db.exists(options, current_value):
			doc.set(fieldname, "")


def _build_basic_employee_payload_from_payroll_row(company: str, row, defaults: dict) -> dict:
	meta = frappe.get_meta("Employee")
	employee_number = cstr(getattr(row, "payroll_employee_id", "") or "").strip()
	first_name, middle_name, last_name = _split_payroll_employee_name(getattr(row, "employee_name", None))
	first_name = first_name or employee_number or _("Payroll")

	payload = {
		"doctype": "Employee",
		"company": company,
		"first_name": first_name,
		"gender": defaults["gender"],
		"date_of_birth": defaults["date_of_birth"],
		"date_of_joining": defaults["date_of_joining"],
		"status": defaults["status"],
	}

	if employee_number:
		payload["employee_number"] = employee_number

	for fieldname, value in (
		("middle_name", middle_name),
		("last_name", last_name),
		("department", _resolve_department_link(getattr(row, "department", None) or getattr(row, "workbook_department", None))),
		("designation", _resolve_designation_link(getattr(row, "designation", None))),
		("nationality", cstr(getattr(row, "nationality", "") or "").strip()),
	):
		if value and meta.has_field(fieldname):
			payload[fieldname] = value

	return payload


def _hydrate_payroll_row_from_employee(row, employee: dict):
	row.employee = employee.get("name") or row.employee
	row.employee_name = employee.get("employee_name") or row.employee_name
	department = _resolve_department_link(employee.get("department") or getattr(row, "department", None))
	if department:
		row.department = department
	designation = _resolve_designation_link(employee.get("designation") or getattr(row, "designation", None))
	if designation:
		row.designation = designation
	row.cost_center = _resolve_cost_center_link(getattr(row, "cost_center", None), employee.get("company") or "") or getattr(row, "cost_center", None)
	if employee.get("nationality"):
		row.nationality = employee.get("nationality")


def _get_source_workbook_sheet(workbook):
	for sheet_name in PREFERRED_SOURCE_WORKBOOK_SHEETS:
		if sheet_name not in workbook.sheetnames:
			continue

		worksheet = workbook[sheet_name]
		try:
			_find_source_header_row(worksheet)
			return worksheet
		except frappe.ValidationError:
			continue

	for worksheet in workbook.worksheets:
		try:
			_find_source_header_row(worksheet)
			return worksheet
		except frappe.ValidationError:
			continue

	frappe.throw(
		_("Could not locate the source payroll sheet in the workbook.<br>تعذّر العثور على شيت الرواتب المصدر داخل الملف."),
		title=_("Sheet Not Found / الشيت غير موجود"),
	)


def _find_source_header_row(worksheet):
	for row_index, values in enumerate(worksheet.iter_rows(min_row=1, max_row=20, values_only=True), start=1):
		header_map = {}
		for column_index, cell_value in enumerate(values):
			canonical = _canonical_workbook_header(cell_value)
			if canonical and canonical not in header_map:
				header_map[canonical] = column_index

		if {"employee_id", "employee_name", "basic_salary", "net_salary"}.issubset(header_map):
			return row_index, header_map

	frappe.throw(
		_("Could not find the payroll header row in the workbook.<br>تعذّر العثور على صف رؤوس الرواتب داخل الملف."),
		title=_("Header Not Found / لم يتم العثور على الرؤوس"),
	)


def _canonical_workbook_header(value) -> str | None:
	normalized = _normalize_header_text(value)
	if not normalized:
		return None

	for fieldname, aliases in WORKBOOK_HEADER_ALIASES.items():
		if normalized in {_normalize_header_text(alias) for alias in aliases}:
			return fieldname

	return None


def _normalize_header_text(value) -> str:
	return " ".join(cstr(value or "").replace("\n", " ").replace("\r", " ").split()).strip()


def _is_empty_source_row(payload: dict) -> bool:
	if _is_blank(payload.get("employee_id")) and _is_blank(payload.get("employee_name")):
		return True

	key_fields = [
		payload.get("employee_id"),
		payload.get("employee_name"),
		payload.get("gross_salary"),
		payload.get("net_salary"),
	]
	return all(_is_blank(value) for value in key_fields)


def _is_zero_salary_leave_row(raw: dict) -> bool:
	net_salary = raw.get("net_salary")
	basic_salary = raw.get("basic_salary")

	if not _is_blank(net_salary) and _to_currency(net_salary) <= 0:
		return True

	if not _is_blank(basic_salary) and _to_currency(basic_salary) <= 0:
		return True

	return False


def _get_duplicate_name_without_cost_center_warnings(raw_rows: list[dict]) -> list[str]:
	groups = {}
	for raw in raw_rows:
		if _is_zero_salary_leave_row(raw):
			continue

		name_value = cstr(raw.get("employee_name") or "").strip()
		name_key = _get_duplicate_name_warning_key(name_value)
		if not name_key:
			continue

		group = groups.setdefault(name_key, {
			"display_name": name_value,
			"all_rows": [],
			"rows_without_safe_identity": [],
		})
		row_label = cstr(raw.get("source_row") or "?")
		group["all_rows"].append(row_label)
		if _is_blank(raw.get("employee_id")) and _is_blank(raw.get("cost_center")):
			group["rows_without_safe_identity"].append(row_label)

	warnings = []
	for group in groups.values():
		if len(group["all_rows"]) < 2 or not group["rows_without_safe_identity"]:
			continue
		warnings.append(
			_(
				"الاسم {0} مكرر في الصفوف {1}، وبعض هذه الصفوف ({2}) لا تحتوي على رقم وظيفي أو مركز تكلفة صريح. "
				"يرجى تعبئة الرقم الوظيفي أو مركز التكلفة لتجنب المطابقة الخاطئة."
			).format(
				group["display_name"],
				", ".join(group["all_rows"][:10]),
				", ".join(group["rows_without_safe_identity"][:10]),
			)
		)

	return warnings


def _map_workbook_rows_to_payroll(company: str, raw_rows: list[dict]) -> tuple[list[dict], list[str]]:
	employees_by_key = _get_company_employee_lookup(company)
	import_rows = []
	warnings = []

	for raw in raw_rows:
		if _is_zero_salary_leave_row(raw):
			warnings.append(
				_(f"Row {raw.get('source_row')}: skipped because salary is zero in the workbook, so the employee is treated as on leave.")
			)
			continue

		employee, matched_by = _match_workbook_employee_for_import(raw, employees_by_key)
		if not employee:
			warnings.append(
				_(f"Row {raw.get('source_row')}: could not match employee {raw.get('employee_id') or raw.get('employee_name')}.")
			)

		basic = _to_currency(raw.get("basic_salary"))
		housing = _to_currency(raw.get("housing_allowance"))
		transport = _to_currency(raw.get("transport_allowance"))
		other_allowances = _to_currency(raw.get("other_allowances"))
		component_gross = round(basic + housing + transport + other_allowances, 2)
		gosi = _to_currency(raw.get("gosi_deduction"))
		overtime = _to_currency(raw.get("additions"))
		gross = _normalize_workbook_gross_salary(
			_to_currency(raw.get("gross_salary")),
			component_gross,
			overtime,
		)
		gosi = _to_currency(raw.get("gosi_deduction"))
		absence_deduction = _to_currency(raw.get("absence_value"))
		late_deduction = _to_currency(raw.get("late_value"))
		penalty_deduction = _to_currency(raw.get("penalty_deduction"))
		advance_deduction = _to_currency(raw.get("advance_deduction"))
		manual_deduction = _to_currency(raw.get("manual_deduction"))
		known_deductions = round(
			gosi
			+ absence_deduction
			+ late_deduction
			+ penalty_deduction
			+ advance_deduction
			+ manual_deduction,
			2,
		)
		total_deductions = _to_currency(raw.get("total_deductions"))
		if not total_deductions:
			total_deductions = known_deductions

		other_deductions = round(manual_deduction + max(total_deductions - known_deductions, 0.0), 2)
		net = _to_currency(raw.get("net_salary"))
		if not net:
			net = round(gross + overtime - total_deductions, 2)

		calculated_net = round(gross + overtime - total_deductions, 2)
		if net and abs(net - calculated_net) > 0.01:
			warnings.append(
				_(
					f"Row {raw.get('source_row')}: net salary mismatch in workbook for "
					f"{(employee or {}).get('name') or raw.get('employee_id') or raw.get('employee_name')}; "
					f"imported net {net:.2f} and calculated net {calculated_net:.2f}."
				)
			)

		import_rows.append({
			"payroll_employee_id": cstr(raw.get("employee_id") or "").strip(),
			"employee": (employee or {}).get("name") or "",
			"employee_name": (employee or {}).get("employee_name") or raw.get("employee_name") or "",
			"workbook_department": cstr(raw.get("department") or raw.get("cost_center") or "").strip(),
			"work_location": cstr(raw.get("work_location") or "").strip(),
			"designation": cstr(raw.get("designation") or "").strip(),
			"salary_mode": cstr(raw.get("salary_mode") or "").strip(),
			"gosi_registration": cstr(raw.get("gosi_registration") or "").strip(),
			"department": _resolve_department_link((employee or {}).get("department")),
			"cost_center": _resolve_cost_center_link(raw.get("cost_center") or raw.get("department"), company),
			"nationality": (employee or {}).get("nationality") or "",
			"working_days": _to_number(raw.get("working_days")),
			"absence_days": _to_number(raw.get("absence_days")),
			"late_hours": _to_number(raw.get("late_hours")),
			"basic_salary": basic,
			"housing_allowance": housing,
			"transport_allowance": transport,
			"other_allowances": other_allowances,
			"gross_salary": gross,
			"gosi_employee_deduction": gosi,
			"sick_leave_deduction": 0.0,
			"loan_deduction": 0.0,
			"absence_deduction": absence_deduction,
			"late_deduction": late_deduction,
			"penalty_deduction": penalty_deduction,
			"advance_deduction": advance_deduction,
			"other_deductions": other_deductions,
			"total_deductions": round(
				gosi
				+ absence_deduction
				+ late_deduction
				+ penalty_deduction
				+ advance_deduction
				+ other_deductions,
				2,
			),
			"overtime_addition": overtime,
			"loan_installments": "",
			"net_salary": net,
		})

		if not employee:
			warnings.append(
				_(
					f"Row {raw.get('source_row')}: imported from workbook without a linked Employee record. "
					"Use Employee Setup only if you need permanent HR records for this payroll row."
				)
			)
		elif matched_by != "employee_id":
			warnings.append(
				_(f"Row {raw.get('source_row')}: matched employee {employee['name']} by {matched_by}.")
			)

	return import_rows, warnings


def _match_workbook_employee_for_import(raw: dict, lookup: dict[str, dict]):
	has_payroll_employee_id = bool(cstr(raw.get("employee_id") or "").strip())
	employee, matched_by = _match_workbook_employee(
		raw,
		lookup,
		allow_name_match=not has_payroll_employee_id,
	)
	if employee or not has_payroll_employee_id:
		return employee, matched_by

	return _match_workbook_employee(
		raw,
		lookup,
		allow_name_match=False,
		allow_compact_name_match=True,
	)


def _resolve_department_link(value) -> str:
	department = cstr(value or "").strip()
	if not department:
		return ""
	return department if frappe.db.exists("Department", department) else ""


def _resolve_designation_link(value) -> str:
	designation = cstr(value or "").strip()
	if not designation:
		return ""
	return designation if frappe.db.exists("Designation", designation) else ""


def _normalize_workbook_gross_salary(raw_gross: float, component_gross: float, overtime: float) -> float:
	if raw_gross:
		if overtime and abs(raw_gross - round(component_gross + overtime, 2)) <= 0.01:
			return component_gross
		return raw_gross
	return component_gross


def _get_company_employee_lookup(company: str) -> dict[str, dict]:
	fields = ["name", "employee_name", "department", "designation", "employee_number", "company"]
	meta = frappe.get_meta("Employee")
	for optional_field in ("nationality", "passport_number", "iqama_number"):
		if meta.has_field(optional_field):
			fields.append(optional_field)

	employees = frappe.get_all("Employee", filters={"company": company}, fields=fields)
	lookup = {}

	for employee in employees:
		for source, matched_by in (
			(employee.get("name"), "name"),
			(employee.get("employee_number"), "employee_id"),
			(employee.get("passport_number"), "passport_number"),
			(employee.get("iqama_number"), "iqama_number"),
			(employee.get("employee_name"), "employee_name"),
		):
			_merge_employee_lookup(lookup, employee, source, matched_by)

	contract_rows = frappe.get_all(
		"Saudi Employment Contract",
		filters={"company": company},
		fields=["employee", "iqama_number", "passport_number"],
	)
	for row in contract_rows:
		employee = next((item for item in employees if item["name"] == row.get("employee")), None)
		if not employee:
			continue
		_merge_employee_lookup(lookup, employee, row.get("iqama_number"), "contract_iqama_number")
		_merge_employee_lookup(lookup, employee, row.get("passport_number"), "contract_passport_number")

	if frappe.db.exists("DocType", "Work Permit Iqama"):
		permit_rows = frappe.get_all(
			"Work Permit Iqama",
			filters={"company": company},
			fields=["employee", "iqama_number"],
		)
		for row in permit_rows:
			employee = next((item for item in employees if item["name"] == row.get("employee")), None)
			if not employee:
				continue
			_merge_employee_lookup(lookup, employee, row.get("iqama_number"), "work_permit_iqama_number")

	return lookup


def _merge_employee_lookup(lookup: dict[str, dict], employee: dict, source, matched_by: str):
	if matched_by == "employee_name":
		keys = _candidate_person_name_lookup_keys(source)
	else:
		keys = _candidate_lookup_keys(source, allow_related_key=False)

	for key in keys:
		existing = lookup.get(key)
		if existing and existing["employee"] and existing["employee"]["name"] != employee["name"]:
			lookup[key] = {"employee": None, "matched_by": matched_by}
			continue
		lookup[key] = {"employee": employee, "matched_by": matched_by}


def _match_workbook_employee(
	raw: dict,
	lookup: dict[str, dict],
	*,
	allow_related_employee_id: bool = True,
	allow_name_match: bool = True,
	allow_compact_name_match: bool = False,
):
	for candidate, matched_by, allow_related_key in (
		(raw.get("employee_id"), "employee_id", allow_related_employee_id),
		(raw.get("national_id"), "iqama_number", False),
		(raw.get("employee_name"), "employee_name", False),
	):
		if matched_by == "employee_name":
			if not allow_name_match and not allow_compact_name_match:
				continue
			keys = _candidate_person_name_lookup_keys(candidate, compact_only=allow_compact_name_match and not allow_name_match)
		else:
			keys = _candidate_lookup_keys(candidate, allow_related_key=allow_related_key)

		for key in keys:
			match = lookup.get(key)
			if match and match.get("employee"):
				return match["employee"], match.get("matched_by") or matched_by

	return None, None


def _candidate_lookup_keys(value, allow_related_key: bool = True) -> list[str]:
	key = _normalize_lookup_key(value)
	if not key:
		return []

	candidates = [key]
	base_key = key.rstrip("abcdefghijklmnopqrstuvwxyz")
	if allow_related_key and base_key and base_key != key and any(char.isdigit() for char in base_key):
		candidates.append(base_key)

	return candidates


def _candidate_person_name_lookup_keys(value, compact_only: bool = False) -> list[str]:
	tokens = _tokenize_person_name(value)
	if not tokens:
		return []

	compact_key = _get_compact_person_name_lookup_key_from_tokens(tokens)
	if compact_only:
		return [compact_key] if compact_key else []

	full_key = " ".join(tokens)
	candidates = [full_key]
	if compact_key and compact_key != full_key:
		candidates.append(compact_key)
	return candidates


def _tokenize_person_name(value) -> list[str]:
	key = _normalize_lookup_key(value)
	if not key:
		return []
	return [token for token in key.split(" ") if token]


def _get_compact_person_name_lookup_key(value) -> str:
	return _get_compact_person_name_lookup_key_from_tokens(_tokenize_person_name(value))


def _get_compact_person_name_lookup_key_from_tokens(tokens: list[str]) -> str:
	if len(tokens) < 3:
		return ""
	if len(tokens) == 3:
		return " ".join(tokens)
	return " ".join([tokens[0], tokens[1], tokens[-1]])


def _get_duplicate_name_warning_key(value) -> str:
	return _get_compact_person_name_lookup_key(value) or _normalize_lookup_key(value)


def _normalize_lookup_key(value) -> str:
	if _is_blank(value):
		return ""
	text = cstr(value).strip().replace("\n", " ")
	if text.lower() == "blank":
		return ""
	try:
		number = float(text)
		if number.is_integer():
			return str(int(number))
	except Exception:
		pass
	return " ".join(text.split()).lower()


def _to_currency(value) -> float:
	return round(_to_number(value), 2)


def _to_number(value) -> float:
	if _is_blank(value):
		return 0.0
	if isinstance(value, str) and value.strip().lower() == "blank":
		return 0.0
	return flt(value)


def _is_blank(value) -> bool:
	return value in (None, "")


def _get_attached_file_content(file_url: str) -> bytes:
	file_row = frappe.db.get_value("File", {"file_url": file_url}, ["name", "file_name", "file_size"], as_dict=True)
	if not file_row:
		frappe.throw(_("Unable to find the uploaded payroll workbook.<br>تعذّر العثور على ملف الرواتب المرفوع."))
	file_extension = splitext(cstr(file_row.file_name or file_url).strip())[1].lower()
	if file_extension not in ALLOWED_WORKBOOK_EXTENSIONS:
		frappe.throw(
			_("Only Excel workbook files are supported.<br>الملفات المدعومة هي ملفات Excel فقط."),
			title=_("Invalid File Type / نوع ملف غير صالح"),
		)
	if flt(file_row.file_size) > MAX_WORKBOOK_FILE_SIZE_BYTES:
		frappe.throw(
			_("The uploaded workbook is too large. Please keep it under 10 MB.<br>ملف الرواتب كبير جداً. يرجى أن يكون أقل من 10 ميجابايت."),
			title=_("Workbook Too Large / ملف كبير جداً"),
		)
	return frappe.get_doc("File", file_row.name).get_content()


def _add_payroll_audit_comment(doc, message: str):
	if not cstr(message or "").strip():
		return
	doc.add_comment("Comment", text=message)


def _month_name_to_num(month_label: str) -> int:
	"""تحويل اسم الشهر الثنائي إلى رقم."""
	MONTHS = {
		"january": 1, "february": 2, "march": 3, "april": 4,
		"may": 5, "june": 6, "july": 7, "august": 8,
		"september": 9, "october": 10, "november": 11, "december": 12,
		"يناير": 1, "فبراير": 2, "مارس": 3, "أبريل": 4,
		"مايو": 5, "يونيو": 6, "يوليو": 7, "أغسطس": 8,
		"سبتمبر": 9, "أكتوبر": 10, "نوفمبر": 11, "ديسمبر": 12,
	}
	# الاسم قد يكون "January / يناير"
	for part in (month_label or "").replace("/", " ").split():
		key = part.strip().lower()
		if key in MONTHS:
			return MONTHS[key]
	return 1


def _get_employee_fetch_fields() -> list[str]:
	fields = ["name", "employee_name", "department", "company"]
	meta = frappe.get_meta("Employee")
	for fieldname in ("employee_number", "designation", "nationality", "custom_nationality"):
		if meta.has_field(fieldname):
			fields.append(fieldname)
	return fields


def _get_unknown_nationality_warning(employee_label: str) -> str:
	return _(
		"Nationality for {0} could not be determined, so the non-Saudi GOSI rate was applied. "
		"Record the nationality on the active Saudi Employment Contract and recalculate. / "
		"تعذّر تحديد جنسية {0}، فطُبّقت نسبة التأمينات لغير السعوديين. "
		"سجّل الجنسية في عقد العمل السعودي النشط ثم أعد الاحتساب."
	).format(employee_label)


def _get_zero_basic_salary_skip_warning(employee_label: str) -> str:
	return _(
		"Skipped employee {0} because basic salary is zero. Update the active Saudi Employment Contract or Employee CTC, then recalculate payroll. / تم تجاوز الموظف {0} لأن الراتب الأساسي صفر. حدّث عقد العمل السعودي النشط أو CTC الموظف ثم أعد احتساب الرواتب."
	).format(employee_label)


def _get_payable_account(company: str) -> str:
	"""الحصول على حساب الرواتب المستحقة للشركة."""
	account = frappe.db.get_value(
		"Account",
		{"company": company, "account_type": "Payable", "is_group": 0},
		"name",
	)
	return account or ""


def auto_create_employment_contracts(
	payroll_docname: str = "SAU-PAY-2026-0004",
	contract_type: str = "غير محدد المدة / Open Ended",
	start_date: str = "2025-01-01",
) -> dict:
	"""
	Auto-create Saudi Employment Contracts for employees that appear in the
	payroll workbook but do not yet have an active contract.

	Run via:
	  bench --site <site> execute \\
	    saudi_hr.saudi_hr.doctype.saudi_monthly_payroll.saudi_monthly_payroll.auto_create_employment_contracts
	"""
	doc = frappe.get_doc("Saudi Monthly Payroll", payroll_docname)
	company = doc.company

	# Resolve workbook file
	workbook_url = doc.source_workbook
	if not workbook_url:
		return {"error": "No source workbook attached to the payroll document."}

	content = _get_attached_file_content(workbook_url)
	if not content:
		return {"error": f"Could not read workbook file: {workbook_url}"}

	raw_rows = _extract_source_workbook_rows(content)
	if not raw_rows:
		return {"error": "Workbook has no data rows."}

	lookup = _get_company_employee_lookup(company)

	created = []
	skipped_no_match = []
	skipped_existing = []
	skipped_zero_salary = []
	errors = []

	for raw in raw_rows:
		employee, _matched_by = _match_workbook_employee_for_import(raw, lookup)
		if not employee:
			skipped_no_match.append(raw.get("employee_name") or raw.get("employee_id") or str(raw))
			continue

		emp_name = employee["name"]

		# Skip if already has an active contract
		existing = frappe.db.get_value(
			"Saudi Employment Contract",
			{"employee": emp_name, "contract_status": "Active / نشط", "docstatus": 1},
			"name",
		)
		if existing:
			skipped_existing.append(f"{emp_name} ({existing})")
			continue

		basic = flt(raw.get("basic_salary"))
		if not basic:
			skipped_zero_salary.append(emp_name)
			continue

		try:
			contract = frappe.get_doc({
				"doctype": "Saudi Employment Contract",
				"naming_series": "SAU-EMP-CONT-.YYYY.-.####",
				"employee": emp_name,
				"company": company,
				"contract_type": contract_type,
				"start_date": start_date,
				"basic_salary": basic,
				"housing_allowance": flt(raw.get("housing_allowance")),
				"transport_allowance": flt(raw.get("transport_allowance")),
				"other_allowances": flt(raw.get("other_allowances")),
			})
			contract.insert(ignore_permissions=True)
			contract.submit()
			created.append(contract.name)
		except Exception as exc:
			errors.append(f"{emp_name}: {exc}")

	frappe.db.commit()

	return {
		"created": len(created),
		"skipped_no_match": len(skipped_no_match),
		"skipped_existing_contract": len(skipped_existing),
		"skipped_zero_salary": len(skipped_zero_salary),
		"errors": len(errors),
		"created_names": created[:20],
		"no_match_names": skipped_no_match[:20],
		"error_details": errors[:10],
	}


def _get_violation_deductions(employee, period_from, period_to):
	"""Get violation deductions from Disciplinary Procedure linked to catalog."""
	if not frappe.db.exists("DocType", "Disciplinary Procedure"):
		return 0.0, []
	meta = frappe.get_meta("Disciplinary Procedure")
	fields = ["name", "penalty_type", "penalty_days", "incident_date", "violation_catalog"]
	if meta.has_field("violation_catalog"):
		pass
	filters = [
		["employee", "=", employee],
		["status", "in", list(DISCIPLINARY_APPROVED_STATUSES)],
		["incident_date", ">=", period_from],
		["incident_date", "<=", period_to],
		["docstatus", "<", 2],
	]
	if meta.has_field("hr_manager_approval"):
		filters.append(["hr_manager_approval", "=", 1])
	procedures = frappe.get_all("Disciplinary Procedure", filters=filters, fields=fields)
	days = 0.0
	refs = []
	for p in procedures:
		d = _procedure_penalty_days(p)
		if d > 0:
			days += d
			refs.append(p.name)
	return days, refs
