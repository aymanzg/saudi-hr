import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, getdate, nowdate

from saudi_hr.saudi_hr import absence_justification as aj
from saudi_hr.saudi_hr.test_support import make_qa_employee


class TestAbsenceJustification(FrappeTestCase):
	"""The employee's side of an Absence Case: notice, justification, decision, acknowledgement."""

	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		self.company = frappe.get_all("Company", pluck="name", limit_page_length=1)[0]
		self.employee = make_qa_employee(self.company, "absence-justify")
		self.other_employee = make_qa_employee(self.company, "absence-other")
		# the built-in Friday/Saturday weekend, so working days are predictable
		frappe.db.set_value("Company", self.company, "default_holiday_list", None)
		for employee in (self.employee, self.other_employee):
			frappe.db.set_value("Employee", employee, "holiday_list", None)
		self.user = frappe.db.get_value("Employee", self.employee, "user_id")
		self.other_user = frappe.db.get_value("Employee", self.other_employee, "user_id")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		super().tearDown()

	def _case(self, status=None, **extra):
		doc = {
			"doctype": "Absence Case",
			"employee": self.employee,
			"absence_type": "Unauthorised Absence / غياب بدون إذن",
			"absence_start_date": add_days(nowdate(), -1),
			"absence_end_date": add_days(nowdate(), -1),
			"description": "QA absence",
		}
		if status:
			doc["status"] = status
		doc.update(extra)
		return frappe.get_doc(doc).insert(ignore_permissions=True)

	def _reload(self, doc):
		return frappe.get_doc("Absence Case", doc.name)

	def _submit_as_employee(self, doc, text="I was in hospital"):
		frappe.set_user(self.user)
		try:
			return aj.submit_absence_justification(doc.name, text)
		finally:
			frappe.set_user("Administrator")

	def test_deadline_counts_three_working_days_past_the_weekend(self):
		# Wednesday -> Thu (1), Fri/Sat off, Sun (2), Mon (3)
		self.assertEqual(aj.justification_deadline(self.employee, "2026-11-18"), getdate("2026-11-23"))
		# Sunday -> Mon, Tue, Wed
		self.assertEqual(aj.justification_deadline(self.employee, "2026-11-15"), getdate("2026-11-18"))

	def test_new_case_notifies_employee_and_sets_deadline(self):
		doc = self._reload(self._case())
		self.assertEqual(doc.self_service_notice, 1)
		self.assertEqual(doc.notice_sent, 1)
		self.assertEqual(doc.status, aj.STATUS_NOTICE_SENT)
		self.assertEqual(getdate(doc.show_cause_deadline), aj.justification_deadline(self.employee))

		frappe.set_user(self.user)
		alerts = aj.get_my_absence_alerts()
		self.assertEqual([row["name"] for row in alerts["awaiting_justification"]], [doc.name])
		self.assertGreater(alerts["awaiting_justification"][0]["working_days_left"], 0)

	def test_case_created_closed_skips_the_flow(self):
		doc = self._reload(self._case(status=aj.STATUS_CLOSED))
		self.assertEqual(doc.self_service_notice, 0)
		self.assertEqual(doc.status, aj.STATUS_CLOSED)

	def test_justification_moves_case_to_review_and_keeps_it_out_of_payroll(self):
		doc = self._case()
		self._submit_as_employee(doc, "<b>sick</b>")
		doc = self._reload(doc)
		self.assertEqual(doc.status, aj.STATUS_RESPONDED)
		self.assertIn("&lt;b&gt;", doc.employee_response)
		self.assertTrue(doc.response_date)

		frappe.set_user(self.user)
		alerts = aj.get_my_absence_alerts()
		self.assertEqual([row["name"] for row in alerts["under_review"]], [doc.name])
		self.assertFalse(alerts["awaiting_justification"])

	def test_another_employee_cannot_answer(self):
		doc = self._case()
		frappe.set_user(self.other_user)
		with self.assertRaises(frappe.PermissionError):
			aj.submit_absence_justification(doc.name, "not mine")

	def test_no_justification_after_deadline(self):
		doc = self._case()
		frappe.db.set_value("Absence Case", doc.name, "show_cause_deadline", add_days(nowdate(), -1))
		with self.assertRaises(frappe.ValidationError):
			self._submit_as_employee(doc)
		self.assertEqual(self._reload(doc).hr_decision, aj.DECISION_NO_RESPONSE)

	def test_reject_needs_a_reason_then_employee_acknowledges(self):
		doc = self._case()
		self._submit_as_employee(doc)

		with self.assertRaises(frappe.ValidationError):
			aj.decide_absence_justification(doc.name, "reject", "")
		aj.decide_absence_justification(doc.name, "reject", "No medical report")
		doc = self._reload(doc)
		self.assertEqual(doc.status, aj.STATUS_CLOSED)
		self.assertEqual(doc.hr_decision, aj.DECISION_REJECTED)
		self.assertEqual(doc.hr_decision_by, "Administrator")

		frappe.set_user(self.user)
		alerts = aj.get_my_absence_alerts()
		self.assertEqual([row["name"] for row in alerts["awaiting_acknowledgement"]], [doc.name])
		with self.assertRaises(frappe.ValidationError):
			aj.acknowledge_absence_violation(doc.name, "ok")
		aj.acknowledge_absence_violation(doc.name, aj.ACK_PHRASE)
		self.assertFalse(aj.get_my_absence_alerts()["awaiting_acknowledgement"])
		frappe.set_user("Administrator")

		doc = self._reload(doc)
		self.assertEqual(doc.violation_acknowledged, 1)
		# acknowledging must not reopen the case for payroll
		self.assertEqual(doc.status, aj.STATUS_CLOSED)

	def test_accept_excuses_the_day(self):
		doc = self._case()
		self._submit_as_employee(doc)
		aj.decide_absence_justification(doc.name, "accept")
		doc = self._reload(doc)
		self.assertEqual(doc.status, aj.STATUS_EXCUSED)
		self.assertEqual(doc.hr_decision, aj.DECISION_ACCEPTED)

		frappe.set_user(self.user)
		alerts = aj.get_my_absence_alerts()
		self.assertFalse(alerts["awaiting_acknowledgement"] or alerts["under_review"] or alerts["awaiting_justification"])

	def test_employee_cannot_decide(self):
		doc = self._case()
		self._submit_as_employee(doc)
		frappe.set_user(self.user)
		with self.assertRaises(frappe.PermissionError):
			aj.decide_absence_justification(doc.name, "accept")

	def test_expiry_closes_only_cases_the_employee_was_told_about(self):
		notified = self._case()
		frappe.db.set_value("Absence Case", notified.name, "show_cause_deadline", add_days(nowdate(), -1))
		legacy = self._case()
		frappe.db.set_value(
			"Absence Case",
			legacy.name,
			{"self_service_notice": 0, "show_cause_deadline": add_days(nowdate(), -1)},
		)

		closed = aj.close_expired_justifications()
		self.assertIn(notified.name, closed)
		self.assertNotIn(legacy.name, closed)

		notified = self._reload(notified)
		self.assertEqual(notified.status, aj.STATUS_CLOSED)
		self.assertEqual(notified.hr_decision, aj.DECISION_NO_RESPONSE)
		self.assertEqual(self._reload(legacy).status, aj.STATUS_NOTICE_SENT)

	def test_closed_case_keeps_status_when_saved_with_a_response(self):
		doc = self._case()
		self._submit_as_employee(doc)
		aj.decide_absence_justification(doc.name, "reject", "Late")
		doc = self._reload(doc)
		doc.description = "edited"
		doc.save(ignore_permissions=True)
		self.assertEqual(self._reload(doc).status, aj.STATUS_CLOSED)
