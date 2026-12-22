import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, add_years, getdate, today

from saudi_hr.saudi_hr.tasks import sync_contract_statuses
from saudi_hr.saudi_hr.test_support import make_qa_employee


class TestContractRenewal(FrappeTestCase):
	"""An ended fixed-term contract renews itself unless the employee left."""

	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		self.company = frappe.get_all("Company", pluck="name", limit_page_length=1)[0]
		self.employee = make_qa_employee(self.company, f"renew-{frappe.generate_hash(length=6)}")
		self.today = getdate(today())
		self.first_day = add_years(self.today, -1)
		frappe.db.set_value("Employee", self.employee, {"date_of_joining": add_years(self.today, -3), "relieving_date": None})
		for name in frappe.get_all("Saudi Employment Contract", {"employee": self.employee, "docstatus": 1}, pluck="name"):
			frappe.get_doc("Saudi Employment Contract", name).cancel()
		# A one-year contract that ended yesterday.
		self.contract = self._contract(self.first_day, add_days(self.today, -1))

	def _contract(self, start, end):
		doc = frappe.get_doc({
			"doctype": "Saudi Employment Contract",
			"employee": self.employee,
			"company": self.company,
			"contract_type": "محدد المدة / Fixed Term",
			"start_date": start,
			"end_date": end,
			"probation_period_days": 90,
			"basic_salary": 4000,
			"housing_allowance": 1000,
		})
		doc.insert()
		doc.submit()
		return doc

	def _renewals(self):
		return frappe.get_all(
			"Saudi Employment Contract",
			filters={"employee": self.employee, "docstatus": 1, "name": ["!=", self.contract.name]},
			fields=["name", "start_date", "end_date", "renewed_from", "basic_salary", "probation_period_days", "contract_status"],
			order_by="start_date",
		)

	def test_ended_contract_renews_for_a_year(self):
		sync_contract_statuses(self.today)
		renewals = self._renewals()
		self.assertEqual(len(renewals), 1)
		renewal = renewals[0]
		self.assertEqual(getdate(renewal.start_date), self.today)
		self.assertEqual(getdate(renewal.end_date), add_days(add_years(self.today, 1), -1))
		self.assertEqual(renewal.renewed_from, self.contract.name)
		self.assertEqual(renewal.basic_salary, 4000)
		self.assertEqual(renewal.probation_period_days, 0)
		self.assertEqual(renewal.contract_status, "Active / نشط")
		self.assertEqual(
			frappe.db.get_value("Saudi Employment Contract", self.contract.name, "contract_status"), "Expired / منتهي"
		)

	def test_a_long_contract_still_renews_for_one_year(self):
		self.contract.cancel()
		self.contract = self._contract(add_years(self.today, -13), add_days(self.today, -1))
		sync_contract_statuses(self.today)
		renewal = self._renewals()[0]
		self.assertEqual(getdate(renewal.end_date), add_days(add_years(self.today, 1), -1))

	def test_running_twice_renews_once(self):
		sync_contract_statuses(self.today)
		sync_contract_statuses(self.today)
		self.assertEqual(len(self._renewals()), 1)

	def test_a_long_gap_renews_until_today_is_covered(self):
		self.contract.cancel()
		self.contract = self._contract(add_years(self.today, -3), add_days(add_years(self.today, -2), -1))
		sync_contract_statuses(self.today)
		renewals = self._renewals()
		self.assertEqual(
			[getdate(r.start_date) for r in renewals],
			[add_years(self.today, -2), add_years(self.today, -1), self.today],
		)
		self.assertEqual([r.contract_status for r in renewals], ["Expired / منتهي", "Expired / منتهي", "Active / نشط"])

	def test_left_employee_is_not_renewed(self):
		frappe.db.set_value("Employee", self.employee, "status", "Left")
		sync_contract_statuses(self.today)
		self.assertEqual(self._renewals(), [])
		self.assertEqual(
			frappe.db.get_value("Saudi Employment Contract", self.contract.name, "contract_status"), "Expired / منتهي"
		)

	def test_employee_relieved_before_the_end_is_not_renewed(self):
		frappe.db.set_value("Employee", self.employee, "relieving_date", add_days(self.today, -30))
		sync_contract_statuses(self.today)
		self.assertEqual(self._renewals(), [])

	def test_a_contract_renewed_by_hand_is_left_alone(self):
		manual = self._contract(self.today, add_years(self.today, 2))
		sync_contract_statuses(self.today)
		self.assertEqual([r.name for r in self._renewals()], [manual.name])

	def test_contract_still_running_is_not_renewed(self):
		sync_contract_statuses(add_days(self.today, -1))
		self.assertEqual(self._renewals(), [])
