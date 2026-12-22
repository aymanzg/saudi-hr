const ABSENCE_CASE_SECTION_DESCRIPTIONS = {
	absence_section: "Record the absence period, its type, and any notice deadline sent to the employee.",
	details_section: "Capture the employee response and any escalation or disciplinary linkage.",
	justification_section: "The employee has 3 working days to justify the absence from self service. Accepting excuses the day; rejecting, or no answer in time, closes the case for payroll deduction.",
};

const ABSENCE_CASE_RESPONDED = "Employee Responded / تم الرد";
const ABSENCE_HR_DECISION_ROLES = ["HR User", "HR Manager"];


frappe.ui.form.on("Absence Case", {
	refresh(frm) {
		apply_absence_case_section_descriptions(frm, ABSENCE_CASE_SECTION_DESCRIPTIONS);
		add_absence_justification_buttons(frm);
	},
});


function apply_absence_case_section_descriptions(frm, descriptions) {
	for (const [fieldname, description] of Object.entries(descriptions)) {
		frm.set_df_property(fieldname, "description", __(description));
	}
	frm.refresh_fields(Object.keys(descriptions));
}


function can_decide_absence_justification() {
	return frappe.session.user === "Administrator"
		|| ABSENCE_HR_DECISION_ROLES.some((role) => frappe.user.has_role(role));
}


function add_absence_justification_buttons(frm) {
	if (frm.is_new() || frm.doc.status !== ABSENCE_CASE_RESPONDED || frm.doc.hr_decision) return;
	if (!can_decide_absence_justification()) return;

	frm.dashboard.set_headline_alert(
		__("The employee submitted a justification and it is waiting for your decision.") +
		"<br>قدم الموظف مبرراً وهو بانتظار قرارك.",
		"orange"
	);

	frm.add_custom_button("قبول العذر / Accept", () => {
		frappe.prompt(
			[{ fieldname: "note", fieldtype: "Small Text", label: "ملاحظة (اختياري) / Note (optional)" }],
			(values) => decide_absence_justification(frm, "accept", values.note),
			"قبول العذر / Accept Justification",
			"قبول / Accept"
		);
	}, "قرار المبرر / Decision");

	frm.add_custom_button("رفض العذر / Reject", () => {
		frappe.prompt(
			[{ fieldname: "note", fieldtype: "Small Text", reqd: 1, label: "سبب الرفض (يظهر للموظف) / Reason (shown to the employee)" }],
			(values) => decide_absence_justification(frm, "reject", values.note),
			"رفض العذر / Reject Justification",
			"رفض / Reject"
		);
	}, "قرار المبرر / Decision");
}


function decide_absence_justification(frm, decision, note) {
	frappe.call({
		method: "saudi_hr.saudi_hr.absence_justification.decide_absence_justification",
		args: { absence_case: frm.doc.name, decision, note: note || "" },
		freeze: true,
		callback(r) {
			if (!r.exc) {
				frappe.show_alert({
					message: decision === "accept" ? "تم قبول العذر / Justification accepted" : "تم رفض العذر / Justification rejected",
					indicator: decision === "accept" ? "green" : "red",
				});
				frm.reload_doc();
			}
		},
	});
}
