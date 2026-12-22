"""Absence justification: the employee's side of an Absence Case.

When HR opens an Absence Case the employee is told on the self-service home
page and has three working days to write a justification.  HR (HR User or HR
Manager) then accepts it, which excuses the day, or rejects it, which closes
the case.  If the three days pass with nothing written the case closes on its
own.  A closed case is what payroll deducts, and the employee is asked to
acknowledge that they have seen the violation.

Cases the admin attendance panel or the payroll bulk register write are
created already closed, so they never enter this flow.  Older cases opened
before the flow existed carry no ``self_service_notice`` and are left alone,
so nothing here closes a case nobody told the employee about.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import add_days, cint, cstr, escape_html, getdate, now_datetime, nowdate, strip_html

ABSENCE_CASE_DOCTYPE = "Absence Case"
JUSTIFICATION_WORKING_DAYS = 3

STATUS_OPEN = "Open / مفتوح"
STATUS_NOTICE_SENT = "Notice Sent / تم إشعار الموظف"
STATUS_RESPONDED = "Employee Responded / تم الرد"
STATUS_EXCUSED = "Excused / عذر مقبول"
STATUS_CLOSED = "Closed / مغلق"

DECISION_ACCEPTED = "Accepted / مقبول"
DECISION_REJECTED = "Rejected / مرفوض"
DECISION_NO_RESPONSE = "No Response / لم يقدم عذر"
# The decisions that leave a violation standing, which the employee must acknowledge.
VIOLATION_DECISIONS = (DECISION_REJECTED, DECISION_NO_RESPONSE)

# Statuses a case is created in that skip the flow (admin panel, bulk register).
DECIDED_STATUSES = (STATUS_CLOSED, STATUS_EXCUSED)

HR_DECISION_ROLES = ("HR User", "HR Manager")
ACK_PHRASE = "أقر بالاطلاع والفهم"
MAX_JUSTIFICATION_LENGTH = 2000


# ─── Working days ────────────────────────────────────────────────────────────

def justification_deadline(employee, from_date=None, working_days=JUSTIFICATION_WORKING_DAYS):
	"""The last day the employee may answer: the Nth working day after from_date.

	Rest days and holidays come from the employee's own Holiday List, the same
	source the attendance panel reads, so a Friday/Saturday weekend or a
	national holiday does not eat into the three days.
	"""
	from saudi_hr.saudi_hr.admin_api import _holiday_dates

	start = getdate(from_date or nowdate())
	# Generous window: three working days never span more than a month, even
	# across Eid.
	off_days = _holiday_dates(employee, add_days(start, 1), add_days(start, 45))
	day = start
	counted = 0
	while counted < working_days:
		day = add_days(day, 1)
		if str(day) not in off_days:
			counted += 1
	return getdate(day)


def working_days_left(employee, deadline, today=None):
	"""Working days from today through the deadline, today included when it is one."""
	from saudi_hr.saudi_hr.admin_api import _holiday_dates

	today = getdate(today or nowdate())
	deadline = getdate(deadline)
	if deadline < today:
		return 0
	off_days = _holiday_dates(employee, today, deadline)
	count = 0
	day = today
	while day <= deadline:
		if str(day) not in off_days:
			count += 1
		day = add_days(day, 1)
	return count


# ─── Notifications ───────────────────────────────────────────────────────────

def _employee_user(employee):
	return frappe.db.get_value("Employee", employee, "user_id") if employee else None


def _notify(users, doc, subject, message=None):
	"""A desk bell notification (and email per the user's settings).  Never blocks the caller."""
	users = [user for user in dict.fromkeys(users or []) if user and user not in ("Guest",)]
	if not users:
		return
	try:
		from frappe.desk.doctype.notification_log.notification_log import enqueue_create_notification

		enqueue_create_notification(
			users,
			{
				"type": "Alert",
				"document_type": ABSENCE_CASE_DOCTYPE,
				"document_name": doc.name,
				"subject": subject,
				"email_content": message or subject,
				"from_user": frappe.session.user if frappe.session.user != "Guest" else "Administrator",
			},
		)
	except Exception:
		frappe.log_error(title="Absence Case notification failed", message=frappe.get_traceback())


def _hr_users():
	users = set()
	for role in HR_DECISION_ROLES:
		users.update(frappe.get_all("Has Role", filters={"role": role, "parenttype": "User"}, pluck="parent"))
	if not users:
		return []
	return frappe.get_all(
		"User", filters={"name": ["in", list(users)], "enabled": 1, "user_type": "System User"}, pluck="name"
	)


def _absence_dates_label(doc):
	start = frappe.utils.formatdate(doc.absence_start_date, "dd-MM-yyyy") if doc.absence_start_date else ""
	end = frappe.utils.formatdate(doc.absence_end_date, "dd-MM-yyyy") if doc.absence_end_date else ""
	return start if not end or end == start else f"{start} - {end}"


# ─── Lifecycle (called from the controller and the scheduler) ───────────────

def open_justification(doc):
	"""Ask the employee for a justification.  Called once, after the case is inserted."""
	if doc.status in DECIDED_STATUSES or cint(doc.get("self_service_notice")):
		return
	if strip_html(cstr(doc.get("employee_response"))).strip():
		return
	deadline = doc.show_cause_deadline or justification_deadline(doc.employee)
	doc.db_set(
		{
			"self_service_notice": 1,
			"notice_sent": 1,
			"show_cause_deadline": deadline,
			"status": STATUS_NOTICE_SENT,
		},
		update_modified=False,
	)
	_notify(
		[_employee_user(doc.employee)],
		doc,
		_("An absence was recorded on {0}. Submit your justification by {1}.<br>"
		  "تم تسجيل غياب بتاريخ {0}. يرجى تقديم المبرر قبل نهاية {1}.").format(
			_absence_dates_label(doc), frappe.utils.formatdate(deadline, "dd-MM-yyyy")
		),
	)


def _has_response(doc):
	return bool(strip_html(cstr(doc.get("employee_response"))).strip())


def _awaiting_filters(extra=None):
	filters = {"self_service_notice": 1, "status": STATUS_NOTICE_SENT}
	filters.update(extra or {})
	return filters


def close_expired_justifications(employee=None):
	"""Close every case whose three working days ran out with no justification.

	Daily from the scheduler, and on demand for one employee when they open
	the self-service page, so the page never offers a form past its deadline.
	"""
	extra = {"show_cause_deadline": ["<", nowdate()]}
	if employee:
		extra["employee"] = employee
	names = frappe.get_all(ABSENCE_CASE_DOCTYPE, filters=_awaiting_filters(extra), pluck="name")
	closed = []
	for name in names:
		doc = frappe.get_doc(ABSENCE_CASE_DOCTYPE, name)
		if _has_response(doc):
			continue
		doc.status = STATUS_CLOSED
		doc.hr_decision = DECISION_NO_RESPONSE
		doc.hr_decision_on = now_datetime()
		doc.hr_decision_note = _(
			"No justification was submitted within {0} working days.<br>"
			"لم يقدم الموظف مبرراً خلال {0} أيام عمل."
		).format(JUSTIFICATION_WORKING_DAYS)
		doc.flags.ignore_permissions = True
		doc.save()
		closed.append(name)
		_notify(
			[_employee_user(doc.employee)],
			doc,
			_("The justification period for your absence on {0} has ended. The absence is recorded as a violation; please acknowledge it.<br>"
			  "انتهت مهلة تقديم المبرر لغياب {0}، وتم اعتماده كمخالفة. يرجى الإقرار بالاطلاع.").format(_absence_dates_label(doc)),
		)
	return closed


# ─── Employee (self-service) ─────────────────────────────────────────────────

def _session_employee():
	if frappe.session.user == "Guest":
		frappe.throw(_("Login required.<br>يجب تسجيل الدخول أولاً."), frappe.PermissionError)
	return frappe.db.get_value("Employee", {"user_id": frappe.session.user, "status": "Active"}, "name") or frappe.db.get_value(
		"Employee", {"user_id": frappe.session.user}, "name"
	)


def _own_case(absence_case):
	employee = _session_employee()
	if not absence_case or not frappe.db.exists(ABSENCE_CASE_DOCTYPE, absence_case):
		frappe.throw(_("Absence case not found.<br>حالة الغياب غير موجودة."), frappe.DoesNotExistError)
	doc = frappe.get_doc(ABSENCE_CASE_DOCTYPE, absence_case)
	if not employee or doc.employee != employee:
		frappe.throw(_("Not authorized.<br>غير مصرح لك."), frappe.PermissionError)
	return doc


def _alert_row(doc, employee):
	row = {
		"name": doc.name,
		"absence_type": doc.absence_type,
		"absence_start_date": cstr(doc.absence_start_date or ""),
		"absence_end_date": cstr(doc.absence_end_date or ""),
		"absence_days": cint(doc.absence_days),
		"deadline": cstr(doc.show_cause_deadline or ""),
		"status": doc.status,
		"hr_decision": doc.get("hr_decision") or "",
		"hr_decision_note": doc.get("hr_decision_note") or "",
	}
	if doc.status == STATUS_NOTICE_SENT and doc.show_cause_deadline:
		row["working_days_left"] = working_days_left(employee, doc.show_cause_deadline)
	return row


@frappe.whitelist()
def get_my_absence_alerts():
	"""What the home page shows: cases waiting for a justification, under review, or to acknowledge."""
	employee = _session_employee()
	empty = {"awaiting_justification": [], "under_review": [], "awaiting_acknowledgement": [], "ack_phrase": ACK_PHRASE}
	if not employee or not frappe.db.exists("DocType", ABSENCE_CASE_DOCTYPE):
		return empty

	close_expired_justifications(employee)

	base = {"employee": employee, "self_service_notice": 1}
	open_cases = frappe.get_all(
		ABSENCE_CASE_DOCTYPE,
		filters=dict(base, status=["in", [STATUS_NOTICE_SENT, STATUS_RESPONDED]]),
		pluck="name",
		order_by="absence_start_date asc",
		limit_page_length=50,
	)
	to_acknowledge = frappe.get_all(
		ABSENCE_CASE_DOCTYPE,
		filters=dict(
			base,
			status=STATUS_CLOSED,
			hr_decision=["in", list(VIOLATION_DECISIONS)],
			violation_acknowledged=0,
		),
		pluck="name",
		order_by="absence_start_date asc",
		limit_page_length=50,
	)
	for name in open_cases + to_acknowledge:
		doc = frappe.get_doc(ABSENCE_CASE_DOCTYPE, name)
		if doc.status == STATUS_NOTICE_SENT and not _has_response(doc):
			empty["awaiting_justification"].append(_alert_row(doc, employee))
		elif doc.status == STATUS_RESPONDED and not doc.get("hr_decision"):
			empty["under_review"].append(_alert_row(doc, employee))
		elif (
			doc.status == STATUS_CLOSED
			and doc.get("hr_decision") in VIOLATION_DECISIONS
			and not cint(doc.get("violation_acknowledged"))
		):
			empty["awaiting_acknowledgement"].append(_alert_row(doc, employee))
	return empty


@frappe.whitelist(methods=["POST"])
def submit_absence_justification(absence_case=None, justification=None, attachments_json=None):
	"""The employee's justification, inside the three working days."""
	from saudi_hr.saudi_hr.api import _attach_files, _load_json_param

	doc = _own_case(absence_case)
	if not cint(doc.get("self_service_notice")) or doc.status != STATUS_NOTICE_SENT or _has_response(doc):
		frappe.throw(
			_("This absence case is not waiting for a justification.<br>حالة الغياب هذه لا تنتظر مبرراً."),
			title=_("Not Allowed / غير مسموح"),
		)
	if doc.show_cause_deadline and getdate(doc.show_cause_deadline) < getdate(nowdate()):
		close_expired_justifications(doc.employee)
		frappe.throw(
			_("The justification period has ended.<br>انتهت مهلة تقديم المبرر."),
			title=_("Deadline Passed / انتهت المهلة"),
		)

	text = cstr(justification).strip()
	if not text:
		frappe.throw(_("Write your justification.<br>يرجى كتابة المبرر."), title=_("Missing Details / بيانات ناقصة"))
	if len(text) > MAX_JUSTIFICATION_LENGTH:
		frappe.throw(
			_("The justification must not exceed {0} characters.<br>يجب ألا يتجاوز المبرر {0} حرف.").format(MAX_JUSTIFICATION_LENGTH)
		)

	attachments = _load_json_param(attachments_json, default=[]) or []
	doc.employee_response = escape_html(text).replace("\n", "<br>")
	doc.response_date = now_datetime()
	doc.status = STATUS_RESPONDED
	doc.flags.ignore_permissions = True
	doc.save()
	attached = _attach_files(doc, attachments)

	_notify(
		_hr_users(),
		doc,
		_("{0} submitted a justification for the absence on {1}.<br>قدم {0} مبرراً لغياب {1}.").format(
			doc.employee_name or doc.employee, _absence_dates_label(doc)
		),
	)
	return {"ok": True, "absence_case": doc.name, "status": doc.status, "attachments": attached}


@frappe.whitelist(methods=["POST"])
def acknowledge_absence_violation(absence_case=None, consent=None):
	"""The employee confirms they have seen the violation.  It does not change the deduction."""
	doc = _own_case(absence_case)
	if doc.status != STATUS_CLOSED or doc.get("hr_decision") not in VIOLATION_DECISIONS:
		frappe.throw(
			_("This absence case has no violation to acknowledge.<br>لا توجد مخالفة للإقرار بها في هذه الحالة."),
			title=_("Not Allowed / غير مسموح"),
		)
	if cint(doc.get("violation_acknowledged")):
		return {"ok": True, "already": True}
	if cstr(consent).strip() != ACK_PHRASE:
		frappe.throw(
			_("Type the acknowledgement phrase exactly: {0}<br>اكتب عبارة الإقرار كما هي: {0}").format(ACK_PHRASE)
		)
	doc.violation_acknowledged = 1
	doc.violation_acknowledged_on = now_datetime()
	doc.flags.ignore_permissions = True
	doc.save()
	return {"ok": True}


# ─── HR decision ─────────────────────────────────────────────────────────────

def _assert_hr_decider():
	roles = set(frappe.get_roles())
	if frappe.session.user != "Administrator" and not roles.intersection(HR_DECISION_ROLES):
		frappe.throw(
			_("Only HR User or HR Manager can decide on a justification.<br>"
			  "قرار المبرر لأخصائي الموارد البشرية أو مدير الموارد البشرية فقط."),
			frappe.PermissionError,
		)


@frappe.whitelist(methods=["POST"])
def decide_absence_justification(absence_case=None, decision=None, note=None):
	"""Accept (the day is excused, no deduction) or reject (the case closes and is deducted)."""
	_assert_hr_decider()
	if not absence_case or not frappe.db.exists(ABSENCE_CASE_DOCTYPE, absence_case):
		frappe.throw(_("Absence case not found.<br>حالة الغياب غير موجودة."), frappe.DoesNotExistError)
	decision = cstr(decision).strip().lower()
	if decision not in ("accept", "reject"):
		frappe.throw(_("Decision must be accept or reject.<br>القرار يجب أن يكون قبول أو رفض."))
	note = cstr(note).strip()
	if decision == "reject" and not note:
		frappe.throw(
			_("Write the reason for rejecting the justification; the employee will see it.<br>"
			  "اكتب سبب رفض المبرر، وسيظهر للموظف."),
			title=_("Reason Required / السبب مطلوب"),
		)

	doc = frappe.get_doc(ABSENCE_CASE_DOCTYPE, absence_case)
	if doc.status != STATUS_RESPONDED or doc.get("hr_decision"):
		frappe.throw(
			_("Only a case where the employee has responded and no decision was made can be decided.<br>"
			  "يمكن اتخاذ القرار فقط في حالة رد فيها الموظف ولم يُتخذ فيها قرار بعد."),
			title=_("Not Allowed / غير مسموح"),
		)

	accepted = decision == "accept"
	doc.status = STATUS_EXCUSED if accepted else STATUS_CLOSED
	doc.hr_decision = DECISION_ACCEPTED if accepted else DECISION_REJECTED
	doc.hr_decision_note = note
	doc.hr_decision_by = frappe.session.user
	doc.hr_decision_on = now_datetime()
	doc.flags.ignore_permissions = True
	doc.save()

	if accepted:
		subject = _("Your justification for the absence on {0} was accepted.<br>تم قبول مبررك لغياب {0}.")
	else:
		subject = _("Your justification for the absence on {0} was rejected. Please acknowledge the violation.<br>"
		            "تم رفض مبررك لغياب {0}. يرجى الإقرار بالاطلاع على المخالفة.")
	_notify([_employee_user(doc.employee)], doc, subject.format(_absence_dates_label(doc)), note or None)
	return {"ok": True, "absence_case": doc.name, "status": doc.status, "hr_decision": doc.hr_decision}
