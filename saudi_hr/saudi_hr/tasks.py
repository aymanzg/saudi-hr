"""
tasks.py — Scheduled Tasks for daily alerts.
"""
import frappe
from frappe.utils import add_days, add_years, getdate, today


DEFAULT_ALERT_MILESTONES = (30, 14, 7, 1, 0)


CONTRACT_ACTIVE = "Active / نشط"
CONTRACT_EXPIRED = "Expired / منتهي"
CONTRACT_SCHEDULED = "Scheduled / مجدول"
CONTRACT_TERMINATED = "Terminated / مُنهى"
EMPLOYEE_LEFT = "Left"
MAX_RENEWALS_PER_RUN = 50
CONTRACT_RENEWAL_YEARS = 1


def sync_contract_statuses(reference_date=None):
	"""Activate scheduled contracts, renew or expire ended ones, once per day.

	A fixed-term contract that has ended is renewed for one year at a time
	unless its employee has left (status Left, or a relieving date on or
	before the contract's end), so payroll always finds a running contract.
	"""
	reference_date = getdate(reference_date or today())
	contracts = frappe.get_all(
		"Saudi Employment Contract",
		filters={"docstatus": 1, "contract_status": ["not in", [CONTRACT_TERMINATED]]},
		fields=["name", "employee", "start_date", "end_date", "contract_status"],
	)
	for contract in contracts:
		if getdate(contract.start_date) > reference_date:
			status = CONTRACT_SCHEDULED
		elif contract.end_date and getdate(contract.end_date) < reference_date:
			status = CONTRACT_EXPIRED
		else:
			status = CONTRACT_ACTIVE
		if contract.contract_status != status:
			frappe.db.set_value(
				"Saudi Employment Contract",
				contract.name,
				"contract_status",
				status,
				update_modified=False,
			)
		if status == CONTRACT_EXPIRED:
			_renew_ended_contract(contract, reference_date)


def _renew_ended_contract(contract, reference_date):
	"""Renew an ended contract until a renewal covers the reference date."""
	if not _contract_should_renew(contract):
		return
	current = contract.name
	for _attempt in range(MAX_RENEWALS_PER_RUN):
		frappe.db.savepoint("contract_renewal")
		try:
			renewal = _create_contract_renewal(current)
		except Exception:
			frappe.db.rollback(save_point="contract_renewal")
			frappe.log_error(
				title=f"Contract renewal failed for {current}",
				message=frappe.get_traceback(),
			)
			return
		if not renewal.end_date or getdate(renewal.end_date) >= reference_date:
			return
		current = renewal.name


def _contract_should_renew(contract):
	"""True for the employee's latest ended contract while they still work here."""
	if not contract.end_date or not contract.employee:
		return False
	employee = frappe.db.get_value(
		"Employee", contract.employee, ["status", "relieving_date"], as_dict=True
	)
	if not employee or employee.status == EMPLOYEE_LEFT:
		return False
	if employee.relieving_date and getdate(employee.relieving_date) <= getdate(contract.end_date):
		return False
	# A later contract (renewed by hand, or already renewed) takes over.
	later = frappe.db.exists(
		"Saudi Employment Contract",
		{
			"employee": contract.employee,
			"docstatus": ["<", 2],
			"name": ["!=", contract.name],
			"start_date": [">", contract.end_date],
		},
	)
	return not later


def _create_contract_renewal(contract_name):
	"""Submit a copy of the contract for one year, starting the next day.

	One year rather than the old contract's length: imported contracts often
	start on the joining date, which would renew them for many years.
	"""
	source = frappe.get_doc("Saudi Employment Contract", contract_name)
	start, end = getdate(source.start_date), getdate(source.end_date)
	new_start = add_days(end, 1)
	new_end = add_days(add_years(new_start, CONTRACT_RENEWAL_YEARS), -1)

	renewal = frappe.copy_doc(source)
	renewal.start_date = new_start
	renewal.end_date = new_end
	renewal.renewed_from = source.name
	renewal.contract_status = CONTRACT_ACTIVE
	# Probation belongs to the first contract only (Art. 54).
	renewal.probation_period_days = 0
	renewal.probation_extended = 0
	renewal.extended_probation_days = 0
	renewal.probation_end_date = None
	renewal.flags.ignore_permissions = True
	renewal.insert()
	renewal.submit()
	renewal.add_comment(
		"Info",
		f"Renewed automatically from {source.name} ({start} to {end}). / "
		f"تم التجديد تلقائياً من العقد {source.name} ({start} إلى {end}).",
	)
	return renewal


def _get_saudi_hr_settings():
	return frappe.get_single("Saudi HR Settings")


def _email_alerts_enabled():
	settings = _get_saudi_hr_settings()
	return bool(settings.send_email_alerts)


def _get_alert_milestones(primary_day: int | None = None) -> set[int]:
	milestones = set(DEFAULT_ALERT_MILESTONES)
	if primary_day is not None:
		milestones.add(int(primary_day))
	return {day for day in milestones if day >= 0}


def _should_send_days_left_alert(days_left: int, primary_day: int | None = None) -> bool:
	return int(days_left) in _get_alert_milestones(primary_day)


def _has_existing_alert(user: str, subject: str, doctype: str, docname=None) -> bool:
	filters = {
		"for_user": user,
		"subject": subject,
		"document_type": doctype,
		"type": "Alert",
	}
	if docname:
		filters["document_name"] = docname
	return bool(frappe.db.exists("Notification Log", filters))


def _get_pending_alert_recipients(recipients, subject: str, doctype: str, docname=None) -> list[str]:
	return [
		user for user in recipients
		if not _has_existing_alert(user, subject, doctype, docname)
	]


def send_iqama_expiry_alerts():
	"""تنبيه انتهاء الإقامة قبل 90 و 30 يوماً."""
	settings = _get_saudi_hr_settings()
	alert_days = settings.iqama_expiry_alert_days or 90

	records = frappe.get_all(
		"Work Permit Iqama",
		filters={
			"iqama_expiry_date": ["between", [today(), add_days(today(), alert_days)]],
			"docstatus": 1,
		},
		fields=["name", "employee", "employee_name", "iqama_expiry_date"],
	)

	for rec in records:
		days_left = (getdate(rec.iqama_expiry_date) - getdate(today())).days
		if not _should_send_days_left_alert(days_left, alert_days):
			continue
		_send_alert(
			subject=f"تنبيه: انتهاء إقامة {rec.employee_name} خلال {days_left} يوم",
			message=f"إقامة الموظف {rec.employee_name} ({rec.employee}) ستنتهي في {rec.iqama_expiry_date}.",
			doctype="Work Permit Iqama",
			docname=rec.name,
		)


def send_contract_expiry_alerts():
	"""تنبيه انتهاء عقود العمل المحددة المدة خلال 60 يوماً."""
	settings = _get_saudi_hr_settings()
	alert_days = settings.contract_expiry_alert_days or 60

	records = frappe.get_all(
		"Saudi Employment Contract",
		filters={
			"contract_type": "محدد المدة / Fixed Term",
			"end_date": ["between", [today(), add_days(today(), alert_days)]],
			"contract_status": "Active / نشط",
		},
		fields=["name", "employee", "employee_name", "end_date"],
	)

	for rec in records:
		days_left = (getdate(rec.end_date) - getdate(today())).days
		if not _should_send_days_left_alert(days_left, alert_days):
			continue
		_send_alert(
			subject=f"تنبيه: انتهاء عقد {rec.employee_name} خلال {days_left} يوم",
			message=f"عقد الموظف {rec.employee_name} ({rec.employee}) ينتهي في {rec.end_date}.",
			doctype="Saudi Employment Contract",
			docname=rec.name,
		)


def send_work_permit_expiry_alerts():
	"""تنبيه انتهاء تصاريح العمل خلال 90 يوماً."""
	settings = _get_saudi_hr_settings()
	alert_days = settings.work_permit_expiry_alert_days or 90

	records = frappe.get_all(
		"Work Permit Iqama",
		filters={
			"work_permit_expiry_date": ["between", [today(), add_days(today(), alert_days)]],
			"docstatus": 1,
		},
		fields=["name", "employee", "employee_name", "work_permit_expiry_date"],
	)

	for rec in records:
		days_left = (getdate(rec.work_permit_expiry_date) - getdate(today())).days
		if not _should_send_days_left_alert(days_left, alert_days):
			continue
		_send_alert(
			subject=f"تنبيه: انتهاء تصريح عمل {rec.employee_name} خلال {days_left} يوم",
			message=f"تصريح عمل {rec.employee_name} ({rec.employee}) ينتهي في {rec.work_permit_expiry_date}.",
			doctype="Work Permit Iqama",
			docname=rec.name,
		)


def send_gosi_due_alerts():
	"""Monthly reminder for unpaid GOSI contributions of the previous payroll month."""
	today_date = getdate(today())
	first_of_month = today_date.replace(day=1)
	previous_month_date = add_days(first_of_month, -1)
	period_month = previous_month_date.strftime("%B")
	period_year = previous_month_date.year

	pending_records = frappe.get_all(
		"GOSI Contribution",
		filters={
			"month": period_month,
			"year": period_year,
			"payment_status": ["!=", "Paid / مدفوع"],
		},
		fields=["name", "employee_name", "company", "total_contribution", "payment_status"],
		order_by="company asc, employee_name asc",
	)

	if not pending_records:
		return

	total_amount = sum((record.total_contribution or 0) for record in pending_records)
	companies = sorted({record.company for record in pending_records if record.company})
	preview = "، ".join(record.employee_name for record in pending_records[:5] if record.employee_name)
	remaining_count = max(0, len(pending_records) - 5)
	if remaining_count:
		preview = f"{preview}، +{remaining_count}" if preview else f"+{remaining_count}"

	message = (
		f"يوجد {len(pending_records)} سجل اشتراك GOSI غير مسدد للفترة {period_month} {period_year}.\n"
		f"إجمالي المبلغ المستحق: {total_amount:,.2f} ريال.\n"
	)
	if companies:
		message += f"الشركات المعنية: {', '.join(companies)}.\n"
	if preview:
		message += f"أمثلة على السجلات: {preview}.\n"
	message += "يرجى مراجعة سجلات GOSI المعلقة وتحديث حالة السداد ورقم المرجع."

	_send_alert(
		subject=f"تنبيه GOSI الشهري: {len(pending_records)} سجل معلق للفترة {period_month} {period_year}",
		message=message,
		doctype="GOSI Contribution",
		docname=pending_records[0].name,
	)


def _send_alert(subject, message, doctype, docname=None):
	"""إرسال تنبيه بريدي + إشعار داخلي لـ HR Manager."""
	hr_managers = frappe.get_all(
		"Has Role",
		filters={"role": "HR Manager", "parenttype": "User"},
		fields=["parent"],
	)
	recipients = [r.parent for r in hr_managers if r.parent != "Guest"]
	recipients = _get_pending_alert_recipients(recipients, subject, doctype, docname)
	if not recipients:
		return

	site_url = frappe.utils.get_url()
	if docname:
		doc_url = f"{site_url}/app/{frappe.scrub(doctype)}/{docname}"
	else:
		doc_url = f"{site_url}/app/{frappe.scrub(doctype)}"

	html_message = f"""
	<div dir="rtl" style="font-family:Arial,Tahoma,sans-serif;font-size:13px;color:#222;padding:20px;">
		<div style="background:#1a5276;color:white;padding:12px 20px;border-radius:5px;margin-bottom:15px;">
			<strong>نظام الموارد البشرية السعودي — Saudi HR</strong>
		</div>
		<p>{message}</p>
		<p style="margin-top:20px;">
			<a href="{doc_url}" style="background:#1a5276;color:white;padding:8px 18px;
			text-decoration:none;border-radius:4px;font-size:13px;">
				عرض المستند ←
			</a>
		</p>
		<hr style="border:1px solid #eee;margin-top:25px;">
		<p style="font-size:11px;color:#888;">هذا البريد تلقائي من نظام الموارد البشرية السعودي</p>
	</div>
	"""

	if recipients and _email_alerts_enabled():
		frappe.sendmail(
			recipients=recipients,
			subject=subject,
			message=html_message,
			reference_doctype=doctype,
			reference_name=docname,
		)

	# Internal system notification
	for user in recipients:
		frappe.publish_realtime(
			"eval_js",
			f"frappe.show_alert({{message: '{subject.replace(chr(39), '')}', indicator: 'orange'}})",
			user=user,
		)
		frappe.get_doc({
			"doctype": "Notification Log",
			"subject": subject,
			"email_content": message,
			"document_type": doctype,
			"document_name": docname,
			"for_user": user,
			"type": "Alert",
		}).insert()


def send_sick_leave_threshold_alerts():
	"""تنبيه عند اقتراب الموظف من حد الإجازة المرضية 90 يوماً."""
	year = getdate(frappe.utils.today()).year
	# Find employees with 75-90 sick days this year
	results = frappe.db.sql("""
		SELECT employee, employee_name, SUM(total_days) as total_sick
		FROM `tabSaudi Sick Leave`
		WHERE YEAR(from_date) = %s AND docstatus = 1
		GROUP BY employee
		HAVING total_sick BETWEEN 75 AND 120
	""", (year,), as_dict=True)

	for rec in results:
		# Find the most recent sick leave record for the employee to use as doc link
		latest_doc = frappe.db.sql(
			"""SELECT name FROM `tabSaudi Sick Leave`
			   WHERE employee=%s AND YEAR(from_date)=%s AND docstatus=1
			   ORDER BY from_date DESC LIMIT 1""",
			(rec.employee, year),
			as_list=True,
		)
		_send_alert(
			subject=f"تنبيه: {rec.employee_name} اقترب من الحد الأقصى للإجازة المرضية ({int(rec.total_sick)} يوم)",
			message=f"الموظف {rec.employee_name} استنفد {int(rec.total_sick)} يوماً مرضياً هذا العام. الحد الأقصى 120 يوماً (م.117).",
			doctype="Saudi Sick Leave",
			docname=latest_doc[0][0] if latest_doc else "",
		)


def send_probation_end_alerts():
	"""تنبيه انتهاء فترة التجربة قبل 14 يوماً (م.53 نظام العمل).
	Alert HR Manager + direct manager when probation ends within 14 days.
	"""
	two_weeks_ahead = add_days(today(), 14)
	records = frappe.get_all(
		"Saudi Employment Contract",
		filters={
			"probation_end_date": ["between", [today(), two_weeks_ahead]],
			"contract_status": "Active / نشط",
		},
		fields=["name", "employee", "employee_name", "probation_end_date", "probation_period_months"],
	)

	for rec in records:
		days_left = (getdate(rec.probation_end_date) - getdate(today())).days
		if not _should_send_days_left_alert(days_left, 14):
			continue
		_send_alert(
			subject=(
				f"تنبيه فترة التجربة: {rec.employee_name} — تنتهي خلال {days_left} يوم"
			),
			message=(
				f"فترة تجربة الموظف {rec.employee_name} ({rec.employee}) ستنتهي في "
				f"{rec.probation_end_date} (خلال {days_left} يوم).\n\n"
				"يُرجى اتخاذ القرار بشأن تثبيته أو إنهاء خدمته قبل انتهاء فترة التجربة "
				"وفقاً لنظام العمل السعودي م.53."
			),
			doctype="Saudi Employment Contract",
			docname=rec.name,
		)


def _doctype_exists(doctype):
	return bool(frappe.db.exists("DocType", doctype))


def _send_due_alerts(doctype, date_field, title_field, subject_label, closed_statuses=None, days_ahead=7, status_field="status"):
	if not _doctype_exists(doctype):
		return

	closed_statuses = closed_statuses or []
	filters = {
		date_field: ["<=", add_days(today(), days_ahead)],
	}
	if closed_statuses:
		filters[status_field] = ["not in", closed_statuses]

	records = frappe.get_all(
		doctype,
		filters=filters,
		fields=["name", title_field, date_field, status_field],
		order_by=f"{date_field} asc",
		limit_page_length=50,
	)
	for rec in records:
		due_date = rec.get(date_field)
		if not due_date:
			continue
		days_left = (getdate(due_date) - getdate(today())).days
		if days_left > days_ahead:
			continue
		title = rec.get(title_field) or rec.name
		_send_alert(
			subject=f"{subject_label}: {title} خلال {days_left} يوم",
			message=(
				f"يوجد بند امتثال يتطلب متابعة: {title}. "
				f"تاريخ الاستحقاق: {due_date}. الحالة الحالية: {rec.get(status_field) or '-'}."
			),
			doctype=doctype,
			docname=rec.name,
		)


def send_ministry_filing_due_alerts():
	_send_due_alerts(
		"Ministry Filing Tracker",
		"due_date",
		"filing_title",
		"تنبيه مهلة بلاغ أو إفصاح للوزارة",
		closed_statuses=["Accepted / مقبول", "Cancelled / ملغى"],
	)


def send_final_settlement_sla_alerts():
	_send_due_alerts(
		"Final Settlement SLA",
		"settlement_due_date",
		"employee_name",
		"تنبيه مهلة مخالصة نهاية الخدمة",
		closed_statuses=["Settled / تمت التسوية", "Cancelled / ملغى"],
		days_ahead=5,
	)


def send_employee_document_custody_alerts():
	_send_due_alerts(
		"Employee Document Custody Log",
		"return_due_date",
		"employee_name",
		"تنبيه إعادة مستندات العامل",
		closed_statuses=["Returned / أعيد للموظف", "Not Held / غير محتفظ به"],
		days_ahead=3,
		status_field="custody_status",
	)


def send_inspection_fine_sla_alerts():
	_send_due_alerts(
		"Inspection Fine SLA",
		"payment_due_date",
		"fine_reference",
		"تنبيه مهلة سداد غرامة تفتيش",
		closed_statuses=["Paid / مدفوعة", "Waived / معفاة", "Closed / مغلقة"],
		days_ahead=10,
	)


def send_wps_correction_due_alerts():
	_send_due_alerts(
		"WPS Submission",
		"correction_due_date",
		"pay_period",
		"تنبيه مهلة تصحيح حماية الأجور",
		closed_statuses=["Accepted / مقبول", "Cancelled / ملغى"],
		days_ahead=5,
	)


def send_work_regulation_review_alerts():
	_send_due_alerts(
		"Work Regulation",
		"next_review_date",
		"regulation_title",
		"تنبيه مراجعة لائحة تنظيم العمل",
		closed_statuses=["Archived / مؤرشفة"],
		days_ahead=30,
	)


def send_expat_authorization_due_alerts():
	_send_due_alerts(
		"Expat Work Authorization Control",
		"due_date",
		"employee_name",
		"تنبيه مهلة إجراء عامل غير سعودي",
		closed_statuses=["Approved / معتمد", "Closed / مغلق"],
		days_ahead=14,
	)


def send_training_disclosure_due_alerts():
	_send_due_alerts(
		"Training Disclosure Register",
		"disclosure_due_date",
		"company",
		"تنبيه مهلة الإفصاح التدريبي",
		closed_statuses=["Accepted / مقبول", "Closed / مغلق"],
		days_ahead=30,
	)


def sync_missing_daily_attendance(from_date=None, to_date=None, employee=None):
	"""Repair Saudi Daily Attendance rows that employee punches never produced.

	Mirrors the mobile check-out aggregation over historical punches: a day with both
	an IN and an OUT gets a single submitted 'Present' row, and any day that already
	has a submitted row only gets its orphaned check-ins linked. Days with only an IN
	or only an OUT are left untouched (they cannot form a valid attendance row).
	"""
	from frappe.utils import get_datetime

	from saudi_hr.saudi_hr.api import _build_daily_attendance, _get_location_for_branch
	from saudi_hr.saudi_hr.attendance_policy import calculate_attendance_variance, resolve_mobile_attendance_policy

	filters = {"attendance": ["is", "not set"]}
	if employee:
		filters["employee"] = employee
	if from_date and to_date:
		filters["time"] = ["between", [f"{getdate(from_date)} 00:00:00", f"{getdate(to_date)} 23:59:59"]]
	elif from_date:
		filters["time"] = [">=", f"{getdate(from_date)} 00:00:00"]
	elif to_date:
		filters["time"] = ["<=", f"{getdate(to_date)} 23:59:59"]

	orphans = frappe.get_all(
		"Saudi Employee Checkin",
		filters=filters,
		fields=["name", "employee", "log_type", "time"],
		order_by="employee asc, time asc",
	)

	groups = {}
	for row in orphans:
		groups.setdefault((row["employee"], getdate(row["time"])), []).append(row)

	created = 0
	linked = 0
	skipped = 0
	for (emp, day), rows in groups.items():
		checkin_names = [row["name"] for row in rows]
		existing = frappe.db.get_value(
			"Saudi Daily Attendance",
			{"employee": emp, "attendance_date": day, "docstatus": 1},
			"name",
		)
		if existing:
			for name in checkin_names:
				frappe.db.set_value("Saudi Employee Checkin", name, "attendance", existing)
			linked += len(checkin_names)
			continue

		in_time = min((get_datetime(row["time"]) for row in rows if row["log_type"] == "IN"), default=None)
		out_time = max((get_datetime(row["time"]) for row in rows if row["log_type"] == "OUT"), default=None)
		if not in_time or not out_time or out_time <= in_time:
			skipped += 1
			continue

		branch = frappe.db.get_value("Employee", emp, "branch")
		location = _get_location_for_branch(branch)
		policy = resolve_mobile_attendance_policy(emp, day, location)
		attendance = _build_daily_attendance(
			emp,
			day,
			in_time,
			out_time,
			location,
			policy,
			calculate_attendance_variance("IN", in_time, policy),
			calculate_attendance_variance("OUT", out_time, policy, in_time=in_time),
		)
		for name in checkin_names:
			frappe.db.set_value("Saudi Employee Checkin", name, "attendance", attendance.name)
		created += 1

	frappe.db.commit()
	return {"created": created, "linked": linked, "skipped": skipped}
