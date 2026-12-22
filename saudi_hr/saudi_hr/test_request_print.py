"""The approvals inbox prints a request with its attachments on the employee's letterhead."""

import io
import unittest
from unittest.mock import patch

import frappe
from pypdf import PdfReader, PdfWriter

from saudi_hr.saudi_hr import request_print
from saudi_hr.saudi_hr.hr_documents import _chrome_binary, _inline_site_images


class TestRequestPrintHelpers(unittest.TestCase):
	def test_paper_gets_the_arabic_half_of_a_label(self):
		self.assertEqual(request_print._arabic("Reason / السبب"), "السبب")
		self.assertEqual(request_print._arabic("Late / Early Departure / تأخر / انصراف مبكر"), "تأخر / انصراف مبكر")
		self.assertEqual(request_print._arabic("أجر كامل (100%)"), "أجر كامل (100%)")
		self.assertEqual(request_print._option_label("salary_certificate"), "شهادة تعريف بالراتب")

	def test_short_values_pair_up_and_long_ones_stand_alone(self):
		rows = [{"label": "a", "value": "1"}, {"label": "b", "value": "x" * 60}, {"label": "c", "value": "2"}]
		self.assertEqual([[row["label"] for row in line] for line in request_print._pairs(rows)], [["b"], ["a", "c"]])

	def test_only_site_images_inside_the_files_folder_are_embedded(self):
		html = '<img src="/files/../../site_config.json.png">'
		self.assertEqual(_inline_site_images(html), html)

	def test_unlisted_doctype_is_refused(self):
		with patch.object(request_print, "assert_portal_access"), patch.object(request_print, "assert_panel_access"):
			with self.assertRaises(frappe.ValidationError):
				request_print.print_request("User", "Administrator")


@unittest.skipUnless(_chrome_binary(), "Chrome is needed to print")
class TestRequestPrintPdf(unittest.TestCase):
	def test_each_attached_pdf_page_gets_its_own_letterhead_page(self):
		doc = frappe.get_last_doc("Saudi Sick Leave") if frappe.db.count("Saudi Sick Leave") else None
		if not doc:
			self.skipTest("No sick leave on this site")
		attachment = PdfWriter()
		attachment.add_blank_page(595, 842)
		attachment.add_blank_page(842, 595)
		buffer = io.BytesIO()
		attachment.write(buffer)

		files = [frappe._dict(name="f1", file_name="report.pdf", file_url="/private/files/report.pdf"),
			frappe._dict(name="f2", file_name="gone.pdf", file_url="/private/files/gone.pdf")]
		contents = {"f1": buffer.getvalue(), "f2": None}
		entry = next(item for item in request_print.LEAVE_REGISTRY if item[0] == doc.doctype)
		with patch.object(request_print, "_attached_files", return_value=files), patch.object(
			request_print, "_file_content", side_effect=lambda file: contents[file.name]
		):
			pdf = PdfReader(io.BytesIO(request_print.render_request_pdf(doc, entry)))

		self.assertEqual(len(pdf.pages), 3)
		first = pdf.pages[0].extract_text()
		self.assertIn(doc.name, first)
