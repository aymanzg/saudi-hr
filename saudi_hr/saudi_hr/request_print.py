"""Print any request in the approvals inbox as one PDF on the employee's company letterhead.

The first page sets out the request: who asked, what, the dates, the reason and the
approval trail. Every file attached to the request (a medical certificate, a hospital
notice) follows on its own letterhead page: an image is placed in the page body, and
each page of an attached PDF is scaled into the same body box, so the whole bundle
reads as one company document.
"""

import base64
import io
import os
import re

import frappe
from frappe import _
from frappe.utils import cint, cstr, format_date, format_datetime, now_datetime
from pypdf import PdfReader, PdfWriter, Transformation

from saudi_hr.saudi_hr.admin_api import (
	LEAVE_REGISTRY,
	_row_state,
	assert_panel_access,
	assert_portal_access,
)
from saudi_hr.saudi_hr.api import HR_SERVICE_REQUEST_TYPES, MOBILE_LEAVE_REQUEST_LABELS
from saudi_hr.saudi_hr.hr_documents import _html_to_pdf, _letter_head

TEMPLATE = "templates/hr_documents/request_print.html"
IMAGE_EXTENSIONS = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp"}
PDF_EXTENSION = ".pdf"
ARABIC_LETTER = re.compile("[\u0600-\u06FF]")
REQUEST_TYPE_LABELS = {**HR_SERVICE_REQUEST_TYPES, **MOBILE_LEAVE_REQUEST_LABELS}
MAX_ATTACHMENTS = 10
MAX_ATTACHMENT_PAGES = 30

# A4 in PDF points, and the body box an attached PDF page is scaled into. The template
# reserves the same box (.slot) on every attachment page, between letterhead and footer.
MM = 72 / 25.4
PAGE_WIDTH, PAGE_HEIGHT = 210 * MM, 297 * MM
SLOT_LEFT, SLOT_RIGHT = 15 * MM, 15 * MM
SLOT_TOP, SLOT_BOTTOM = 70 * MM, 32 * MM

STATE_LABELS = {
	"draft": "مسودة",
	"pending": "بانتظار الموافقة",
	"approved": "معتمد",
	"rejected": "مرفوض",
	"cancelled": "ملغى",
}
WORKFLOW_STATE_LABELS = {
	"Draft": "مسودة",
	"Pending Supervisor Review": "بانتظار المشرف",
	"Pending HR Review": "بانتظار الموارد البشرية",
	"Pending HR Manager Review": "بانتظار مدير الموارد البشرية",
	"Pending GM Review": "بانتظار المدير العام",
	"GM Approved": "معتمد من المدير العام",
	"Completed": "مكتمل",
	"Cancelled": "ملغى",
	"Rejected by Supervisor": "مرفوض من المشرف",
	"Rejected by HR": "مرفوض من الموارد البشرية",
	"Rejected by HR Manager": "مرفوض من مدير الموارد البشرية",
	"Rejected by GM": "مرفوض من المدير العام",
}

# Shown in the page header, or not worth a line on paper
SKIPPED_FIELDS = {
	"employee",
	"employee_name",
	"company",
	"department",
	"designation",
	"naming_series",
	"amended_from",
	"workflow_state",
	"status",
}
SKIPPED_FIELDTYPES = {
	"Table",
	"Table MultiSelect",
	"Attach",
	"Attach Image",
	"HTML",
	"Button",
	"Section Break",
	"Column Break",
	"Tab Break",
	"Fold",
	"Heading",
	"Signature",
	"Password",
	"Code",
	"JSON",
	"Geolocation",
	"Image",
}


@frappe.whitelist(methods=["GET"])
def print_request(doctype, name):
	assert_portal_access()
	assert_panel_access("approvals")
	doctype = cstr(doctype).strip()
	entry = next((item for item in LEAVE_REGISTRY if item[0] == doctype), None)
	if not entry:
		frappe.throw(_("لا يمكن طباعة هذا النوع من الطلبات."), frappe.ValidationError)
	if not frappe.has_permission(doctype, "read", doc=cstr(name), throw=False):
		frappe.throw(_("لا تملك صلاحية طباعة هذا الطلب."), frappe.PermissionError)

	doc = frappe.get_doc(doctype, cstr(name))
	frappe.local.response.filename = f"{doc.name}.pdf"
	frappe.local.response.filecontent = render_request_pdf(doc, entry)
	frappe.local.response.type = "pdf"


def render_request_pdf(doc, entry):
	employee = _employee(doc)
	files = _attached_files(doc)
	context = {
		"doc": doc,
		"title": _arabic(entry[1]),
		"kind": _option_label(cstr(doc.get(entry[5]))) if entry[5] and doc.get(entry[5]) else "",
		"employee": employee,
		"state": WORKFLOW_STATE_LABELS.get(doc.get("workflow_state"))
		or STATE_LABELS.get(_row_state(doc.as_dict()), cstr(doc.get("workflow_state") or doc.get("status"))),
		"created_on": format_datetime(doc.creation, "dd/MM/yyyy HH:mm"),
		"printed_on": format_datetime(now_datetime(), "dd/MM/yyyy HH:mm"),
		"printed_by": frappe.utils.get_fullname(frappe.session.user),
		"details": _pairs(_details(doc, entry)),
		"trail": _approval_trail(doc),
		"images": [],
		"attachments": [],
	}
	context.update(_letter_head(employee.company))

	pdf_pages = []
	for file in files:
		extension = os.path.splitext(file.file_name or file.file_url or "")[1].lower()
		content = _file_content(file)
		printable = extension in IMAGE_EXTENSIONS or extension == PDF_EXTENSION
		context["attachments"].append({"name": file.file_name, "missing": content is None, "printable": printable})
		if not content:
			continue
		if extension in IMAGE_EXTENSIONS:
			encoded = base64.b64encode(content).decode()
			context["images"].append(
				{"name": file.file_name, "src": f"data:{IMAGE_EXTENSIONS[extension]};base64,{encoded}"}
			)
		elif extension == PDF_EXTENSION:
			pdf_pages.extend((file.file_name, page) for page in _pdf_pages(content, file.file_name))

	# One empty letterhead frame per attached PDF page, which the page is then laid onto
	context["pdf_slots"] = [name for name, _page in pdf_pages]
	base = PdfReader(io.BytesIO(_html_to_pdf(frappe.render_template(TEMPLATE, context))))

	writer = PdfWriter()
	frame_start = len(base.pages) - len(pdf_pages)
	for index, page in enumerate(base.pages):
		if index >= frame_start:
			_lay_onto(page, pdf_pages[index - frame_start][1])
		writer.add_page(page)
	output = io.BytesIO()
	writer.write(output)
	return output.getvalue()


def _employee(doc):
	fields = ["name", "employee_name", "company", "department", "designation", "custom_company_name"]
	employee = frappe.db.get_value("Employee", doc.get("employee"), fields, as_dict=True) if doc.get("employee") else None
	if not employee:
		employee = frappe._dict({"name": "", "employee_name": doc.get("employee_name") or "", "company": doc.get("company")})
	employee.company = employee.company or doc.get("company") or frappe.defaults.get_user_default("Company")
	employee.company_name = employee.get("custom_company_name") or employee.company or ""
	employee.department = _arabic(cstr(employee.get("department")).rsplit(" - ", 1)[0])
	return employee


def _attached_files(doc):
	return frappe.get_all(
		"File",
		filters={"attached_to_doctype": doc.doctype, "attached_to_name": doc.name, "is_folder": 0},
		fields=["name", "file_name", "file_url"],
		order_by="creation asc",
		limit=MAX_ATTACHMENTS,
	)


def _file_content(file):
	"""The file's bytes, or None when the record points at a file missing from disk."""
	try:
		return frappe.get_doc("File", file.name).get_content()
	except (FileNotFoundError, OSError):
		return None


def _pdf_pages(content, file_name):
	try:
		reader = PdfReader(io.BytesIO(content))
		if reader.is_encrypted:
			reader.decrypt("")
		return list(reader.pages)[:MAX_ATTACHMENT_PAGES]
	except Exception:
		frappe.log_error(f"Could not open attached PDF {file_name}", "Request Print")
		return []


def _lay_onto(frame, page):
	"""Scale an attached page to fit the frame's body box, centred, keeping its shape."""
	box = page.cropbox
	width, height = float(box.width), float(box.height)
	rotation = cint(page.get("/Rotate") or 0) % 360
	if rotation:
		page.transfer_rotation_to_content()
		box = page.cropbox
		width, height = float(box.width), float(box.height)
	if not width or not height:
		return

	slot_width = PAGE_WIDTH - SLOT_LEFT - SLOT_RIGHT
	slot_height = PAGE_HEIGHT - SLOT_TOP - SLOT_BOTTOM
	scale = min(slot_width / width, slot_height / height)
	x = SLOT_LEFT + (slot_width - width * scale) / 2 - float(box.left) * scale
	y = SLOT_BOTTOM + (slot_height - height * scale) / 2 - float(box.bottom) * scale

	# Chrome may print the frame a hair off A4; scale the placement to its real size
	frame_width, frame_height = float(frame.mediabox.width), float(frame.mediabox.height)
	fx, fy = frame_width / PAGE_WIDTH, frame_height / PAGE_HEIGHT
	transform = Transformation().scale(scale * fx, scale * fy).translate(x * fx, y * fy)
	frame.merge_transformed_page(page, transform)


def _details(doc, entry):
	"""What the employee asked for. Read-only fields are the system's own working (policy
	cycles, pay rates) and crowd the page, so only the request's dates and days survive."""
	kept_read_only = {field for field in entry[2:5] if field}
	rows = []
	for df in doc.meta.fields:
		if df.fieldtype in SKIPPED_FIELDTYPES or df.fieldname in SKIPPED_FIELDS:
			continue
		if cint(df.hidden) or cint(df.print_hide):
			continue
		if cint(df.read_only) and df.fieldname not in kept_read_only:
			continue
		value = doc.get(df.fieldname)
		if value in (None, "") or (df.fieldtype in ("Int", "Float", "Currency", "Percent") and not value):
			continue
		if df.fieldtype == "Check":
			if not cint(value):
				continue
			value = "نعم"
		elif df.fieldtype == "Date":
			value = format_date(value, "dd/mm/yyyy")
		elif df.fieldtype == "Datetime":
			value = format_datetime(value, "dd/MM/yyyy HH:mm")
		elif df.fieldtype == "Time":
			value = cstr(value)[:5]
		elif df.fieldtype in ("Float", "Percent"):
			value = ("%g" % float(value))
		elif df.fieldtype == "Currency":
			value = f"{float(value):,.2f}"
		else:
			value = _option_label(cstr(value))
		rows.append({"label": _arabic(df.label or df.fieldname), "value": value})
	return rows


def _pairs(rows):
	"""Short values sit two to a table row; a long one (a reason) takes a row of its own."""
	lines, pending = [], []
	for row in rows:
		if len(cstr(row["value"])) > 40:
			lines.append([row])
			continue
		pending.append(row)
		if len(pending) == 2:
			lines.append(pending)
			pending = []
	if pending:
		lines.append(pending)
	return lines


def _approval_trail(doc):
	comments = frappe.get_all(
		"Comment",
		filters={"reference_doctype": doc.doctype, "reference_name": doc.name, "comment_type": "Workflow"},
		fields=["content", "owner", "creation"],
		order_by="creation asc",
	)
	return [
		{
			"state": WORKFLOW_STATE_LABELS.get(row.content, row.content),
			"by": frappe.utils.get_fullname(row.owner),
			"on": format_datetime(row.creation, "dd/MM/yyyy HH:mm"),
		}
		for row in comments
	]


def _arabic(label):
	"""Labels and options here are written "English / عربي"; paper gets the Arabic half,
	which starts at the first part written in Arabic ("Late / Early / تأخر / انصراف")."""
	label = cstr(label).strip()
	parts = label.split(" / ")
	start = next((index for index, part in enumerate(parts) if ARABIC_LETTER.search(part)), None)
	return " / ".join(parts[start:]).strip() if start else label


def _option_label(value):
	"""Request types are stored as codes such as salary_certificate."""
	return _arabic(REQUEST_TYPE_LABELS.get(value, value))
