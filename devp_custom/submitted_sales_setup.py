import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.custom.doctype.property_setter.property_setter import make_property_setter

from devp_custom.informational_batch_reference import REFERENCES
from devp_custom.submitted_payment_schedule import SCHEDULE_FIELDS
from devp_custom.submitted_sales import BATCH_DATES, DOCTYPE_ITEMS, INFORMATIONAL_BATCH, TRANSPORT_FIELDS


BATCH_ALLOCATION = "parent?.__onload?.devp_batch_allocations?.[doc.name]"
LOCKED_BATCH = f"Boolean({BATCH_ALLOCATION})"
BATCH_DETAILS_VISIBLE = (
    f"eval:Boolean({BATCH_ALLOCATION}?.show || parent?.__onload?.devp_informational_batch_rows?.includes(doc.name)"
    f" || (doc.docstatus === 1 && doc.{INFORMATIONAL_BATCH}))"
)
GOVERNMENT_TRANSPORT = "doc.docstatus === 1 && (doc.ewaybill || doc.irn)"

# Keep the deployed Sales Invoice client script in sync with the source
# fixture.  This is intentionally limited to Sales Invoice; Delivery Note and
# Sales Order continue to use ERPNext's standard amount calculation.
PRICE_CALCULATION_SCRIPT = r'''frappe.ui.form.on('Sales Invoice Item', {
    qty: function(frm, cdt, cdn) {
        sync_manual_amount(frm, cdt, cdn, true);
    },
    rate: function(frm, cdt, cdn) {
        const row = locals[cdt] && locals[cdt][cdn];
        if (row && !row.__syncing_manual_amount) row.__devp_selected_rate = row.rate;
        sync_manual_amount(frm, cdt, cdn, false);
    },
    // Manual Amount intentionally has no custom handler. Direct edits use
    // Frappe's normal field persistence and cannot affect calculations.
});

function sync_manual_amount(frm, cdt, cdn, preserve_rate) {
    const row = locals[cdt] && locals[cdt][cdn];
    if (!row || row.__syncing_manual_amount) return;

    row.__syncing_manual_amount = true;
    const original_rate = row.__devp_selected_rate ?? row.rate;
    let finalized = false;
    const finalize = () => {
        const current = locals[cdt] && locals[cdt][cdn];
        if (!current || finalized) return;
        finalized = true;
        // ERPNext may reapply a price list while handling Quantity. Restore
        // the existing Rate for that event without triggering a rate event.
        if (preserve_rate && current.rate !== original_rate) {
            current.rate = original_rate;
        }
        if (preserve_rate) current.__devp_selected_rate = original_rate;
        frm.trigger('calculate_taxes_and_totals');
        const amount = flt(current.amount, precision('amount', current));
        Promise.resolve(frappe.model.set_value(cdt, cdn, 'manual_amount', amount))
            .finally(() => {
                if (locals[cdt] && locals[cdt][cdn]) {
                    locals[cdt][cdn].__syncing_manual_amount = false;
                }
            });
    };
    // Complete after ERPNext's pricing requests and callbacks settle.  This
    // prevents a stale price-list response from replacing the selected rate.
    frappe.after_ajax(finalize);
}'''


def sync_price_calculation_client_script():
    """Replace the legacy manual-amount coupling on the installed site."""
    name = "Price Calculation"
    # Disable only duplicate enabled Sales Invoice scripts that contain the
    # obsolete manual-amount calculation.  Other client scripts are untouched.
    for row in frappe.get_all(
        "Client Script", filters={"dt": "Sales Invoice", "enabled": 1}, fields=["name", "script"]
    ):
        if row.name != name and any(
            marker in (row.script or "")
            for marker in ("update_row_values", "manual_amount /", "manual_amount")
        ):
            frappe.db.set_value("Client Script", row.name, "enabled", 0)
    if not frappe.db.exists("Client Script", {"name": name, "dt": "Sales Invoice"}):
        return
    script = frappe.get_doc("Client Script", name)
    if script.script != PRICE_CALCULATION_SCRIPT:
        script.script = PRICE_CALCULATION_SCRIPT
        script.enabled = 1
        script.save(ignore_permissions=True)


def get_property_setter_name(doctype, fieldname, prop):
    return frappe.db.get_value("Property Setter", {
        "doc_type": doctype,
        "field_name": fieldname if fieldname else ("is", "not set"),
        "property": prop,
    })


def set_property(meta, fieldname, prop, value, fieldtype, *, explicit=False):
    target = meta.get_field(fieldname) if fieldname else meta
    name = get_property_setter_name(meta.name, fieldname, prop)
    if name:
        setter = frappe.get_doc("Property Setter", name)
        if setter.value != str(value) or setter.property_type != fieldtype:
            setter.value = str(value)
            setter.property_type = fieldtype
            setter.flags.validate_fields_for_doctype = True
            setter.save(ignore_permissions=True)
    elif explicit or target.get(prop) != value:
        make_property_setter(
            meta.name, fieldname, prop, value, fieldtype, for_doctype=not fieldname
        )


def enable_submitted_fields(meta, fieldnames):
    custom_fields = []
    for fieldname in fieldnames:
        field = meta.get_field(fieldname)
        if not field:
            continue
        if field.get("is_custom_field"):
            custom_fields.append(dict(fieldname=fieldname, allow_on_submit=1))
        else:
            set_property(meta, fieldname, "allow_on_submit", 1, "Check", explicit=True)

    if not custom_fields:
        return
    create_custom_fields({meta.name: custom_fields})
    for field in custom_fields:
        fieldname = field["fieldname"]
        name = get_property_setter_name(meta.name, fieldname, "allow_on_submit")
        if not name:
            continue
        setter = frappe.get_doc("Property Setter", name)
        if setter.is_system_generated and setter.value == "1":
            # Earlier releases stored this override on the Property Setter instead.
            frappe.delete_doc("Property Setter", name, ignore_permissions=True)
        elif setter.value != "1":
            set_property(meta, fieldname, "allow_on_submit", 1, "Check")


def configure_batch_fields():
    create_custom_fields({
        doctype: [dict(
            fieldname=REFERENCES, label="Informational Batch References",
            fieldtype="Table", options="Informational Batch Reference", insert_after="items",
            depends_on="eval:false", read_only=1, no_copy=1, allow_on_submit=1,
        )]
        for doctype in DOCTYPE_ITEMS
    })
    for doctype in DOCTYPE_ITEMS:
        parent_meta = frappe.get_meta(doctype)
        if doctype == "Delivery Note" and parent_meta.has_field(REFERENCES):
            set_property(parent_meta, REFERENCES, "read_only", 0, "Check", explicit=True)
    for doctype, child in DOCTYPE_ITEMS.items():
        meta = frappe.get_meta(child)
        fields = [
            dict(
                fieldname=fieldname, label=label, fieldtype="Date",
                insert_after=insert_after, read_only=1,
            )
            for fieldname, label, insert_after in (
                ("batch_expiry_date", "Batch Expiry Date", "batch_no"),
                ("batch_manufacturing_date", "Batch Manufacturing Date", "batch_expiry_date"),
            )
            if not meta.has_field(fieldname)
        ]
        fields.append(dict(
            fieldname="custom_posted_batches", label="Batch Details", fieldtype="HTML",
            insert_after="item_code",
            depends_on="item_code" if doctype == "Delivery Note" else (
                f"{BATCH_DETAILS_VISIBLE} || parent?.{REFERENCES}?.some(ref => ref.item_row === doc.name)"
            ),
        ))
        fields.append(dict(
            fieldname=INFORMATIONAL_BATCH, label="Informational Batch Reference",
            fieldtype="Link", options="Batch", insert_after="custom_posted_batches",
            hidden=1, print_hide=1, no_copy=1, allow_on_submit=1,
        ))
        create_custom_fields({child: fields})
        meta = frappe.get_meta(child)
        enable_submitted_fields(meta, BATCH_DATES)
        # These are informational snapshots, not stock allocation fields.  They
        # may be corrected on an authorized submitted document while remaining
        # independent from ERPNext's stock batch fields.
        for fieldname in BATCH_DATES:
            set_property(meta, fieldname, "read_only", 0, "Check", explicit=True)

        if doctype == "Sales Invoice":
            enable_submitted_fields(meta, ("batch_no", "item_name"))
            # Keep explicit Property Setters for the permitted line-level
            # fields. This is the same idempotent path used for transport
            # fields and makes effective metadata independent of field origin.
            for fieldname in (
                "item_name", "description", "customer_description", "batch_no",
                *BATCH_DATES,
            ):
                if meta.has_field(fieldname):
                    set_property(meta, fieldname, "allow_on_submit", 1, "Check", explicit=True)
            # Item Name is a line-level presentation value.  Expose it in the
            # grid and print formats without changing the Item master or Item
            # Code used by stock and accounting.
            set_property(meta, "item_name", "in_list_view", 1, "Check", explicit=True)
            set_property(meta, "item_name", "print_hide", 0, "Check", explicit=True)
        else:
            # Keep the standard physical field eligible for the normal
            # submitted-document permission calculation.  Stock-linked
            # changes are still rejected by validate_submitted_edit() and
            # must use Posted Batch Correction.
            set_property(meta, "batch_no", "allow_on_submit", 1, "Check", explicit=True)
            # Delivery Note uses the standard batch_no as the physical stock
            # allocation. Keep the legacy informational field available for
            # historical data, but never present it as the stock batch.
            set_property(meta, INFORMATIONAL_BATCH, "hidden", 1, "Check", explicit=True)
            set_property(meta, INFORMATIONAL_BATCH, "in_list_view", 0, "Check", explicit=True)
            # The standard Delivery Note Item batch field is the physical
            # allocation column. Keep it visible in the main grid for both
            # draft and submitted documents; this does not alter its query or
            # stock validation behavior.
            set_property(meta, "batch_no", "hidden", 0, "Check", explicit=True)
            set_property(meta, "batch_no", "in_list_view", 1, "Check", explicit=True)
            set_property(meta, "batch_no", "columns", 2, "Int", explicit=True)
        # Delivery Note batch_no is the physical allocation field.  It must
        # remain visible in both draft and submitted documents; submitted
        # replacement is routed through Posted Batch Correction rather than
        # being made writable in-place.
        draft_batch_condition = "true" if doctype == "Delivery Note" else "true"
        submitted_batch_condition = (
            "true" if doctype == "Delivery Note"
            else "parent?.__onload?.devp_informational_batch_fields?.[doc.name] === 'batch_no'"
        )
        set_property(
            meta, "batch_no", "depends_on",
            f"eval:doc.docstatus === 1 ? ({submitted_batch_condition}) : ({draft_batch_condition})",
            "Data",
        )
        for fieldname in BATCH_DATES:
            set_property(meta, fieldname, "depends_on", f"eval:!({LOCKED_BATCH})", "Data")

    # The reference table is deliberately hidden from the standard layout;
    # its existing editor writes through the normal document update path.
    # Keep the table and its existing fields updateable after submission,
    # without changing any physical Delivery Note item fields.
    reference_meta = frappe.get_meta("Informational Batch Reference")
    for fieldname in ("item_row", "batch_no", "manufacturing_date", "expiry_date"):
        if reference_meta.has_field(fieldname):
            set_property(reference_meta, fieldname, "allow_on_submit", 1, "Check", explicit=True)


def install():
    sync_price_calculation_client_script()
    fields = {}
    for doctype, child in DOCTYPE_ITEMS.items():
        parent_meta = frappe.get_meta(doctype)
        fields[doctype] = [
            dict(
                fieldname="custom_internal_transport_details", label="Internal Transport Details",
                fieldtype="Small Text", insert_after="transporter_info", no_copy=1, print_hide=1,
                depends_on=f"eval:{GOVERNMENT_TRANSPORT}", allow_on_submit=1,
                description="Record local transporter, receipt number and date, vehicle, mode or driver details here. This field is for internal records.",
            ),
        ]
        if doctype == "Delivery Note":
            fields[doctype].append(
                dict(
                    fieldname="custom_informational_only",
                    label="Informational Only (No Stock Posting)",
                    fieldtype="Check",
                    insert_after="is_return",
                    no_copy=1,
                    allow_on_submit=0,
                    description=(
                        "Explicitly submit this Delivery Note without inventory movement. "
                        "Do not use with Sales Orders, Pick Lists, returns or packed items."
                    ),
                )
            )
        if not parent_meta.has_field("transporter_info"):
            fields[doctype].pop()
        if parent_meta.has_field("custom_terms_revision_reason"):
            # Keep the historical values available in Version history.
            fields[doctype].append(dict(fieldname="custom_terms_revision_reason", hidden=1, allow_on_submit=0))

    create_custom_fields(fields)

    for doctype, child in DOCTYPE_ITEMS.items():
        meta = frappe.get_meta(doctype)
        set_property(meta, None, "track_changes", 1, "Check")
        enable_submitted_fields(meta, ("tc_name", "terms", "description_sales_invoice", *TRANSPORT_FIELDS))
        meta = frappe.get_meta(doctype)

        for fieldname in TRANSPORT_FIELDS:
            field = meta.get_field(fieldname)
            if not field:
                continue
            # Keep an explicit DocField Property Setter for every existing
            # Sales Invoice transport input.  Some of these fields originate
            # from India Compliance as Custom Fields, where changing the
            # Custom Field row alone does not satisfy the requested metadata
            # contract.  set_property updates an existing setter in place.
            set_property(meta, fieldname, "allow_on_submit", 1, "Check", explicit=True)
            # India Compliance marks fetched display fields such as
            # transporter_name read-only at the DocField level. That static
            # flag wins after allow_on_submit is evaluated, so authorized
            # submitted edits never reach the control. Clear only the static
            # flag; the conditional statutory lock below remains in force.
            set_property(meta, fieldname, "read_only", 0, "Check", explicit=True)
            existing = field.read_only_depends_on
            if existing and not existing.startswith("eval:"):
                condition = f"doc[{existing!r}] || ({GOVERNMENT_TRANSPORT})"
            elif existing and GOVERNMENT_TRANSPORT not in existing:
                condition = f"({existing[5:]}) || ({GOVERNMENT_TRANSPORT})"
            else:
                condition = existing[5:] if existing else GOVERNMENT_TRANSPORT
            set_property(meta, fieldname, "read_only_depends_on", "eval:" + condition, "Data")

        meta = frappe.get_meta(child)
        enable_submitted_fields(meta, ("description", "description_sales_invoice", "customer_description"))

    configure_batch_fields()

    invoice = frappe.get_meta("Sales Invoice")
    # The Items table itself must be writable for Frappe to render its
    # allow-on-submit child controls as inline editors.  Structural changes
    # remain blocked by validate_submitted_edit and the client-side grid flags.
    set_property(invoice, "items", "allow_on_submit", 1, "Check", explicit=True)
    delivery_note = frappe.get_meta("Delivery Note")
    set_property(delivery_note, "items", "allow_on_submit", 1, "Check", explicit=True)
    enable_submitted_fields(invoice, ("payment_terms_template", "payment_schedule", "due_date"))
    set_property(invoice, "payment_terms_template", "read_only_depends_on",
                 "eval:doc.docstatus === 1 && doc.__onload?.devp_schedule_blocker !== ''", "Data")
    set_property(invoice, "payment_schedule", "read_only_depends_on", "eval:doc.docstatus === 1", "Data")
    set_property(invoice, "due_date", "read_only_depends_on", "eval:doc.docstatus === 1", "Data")
    schedule = frappe.get_meta("Payment Schedule")
    enable_submitted_fields(schedule, SCHEDULE_FIELDS)
    for field in SCHEDULE_FIELDS:
        set_property(schedule, field, "read_only_depends_on", "eval:parent?.docstatus === 1", "Data")

    # The existing Desk script restores draft descriptions after ERPNext's item mapping.
    # Submitted values must stay exactly as returned by the server.
    name = "Description edit"
    if frappe.db.exists("Client Script", {"name": name, "dt": "Sales Invoice"}):
        script = frappe.get_doc("Client Script", name)
        guard = "        if (frm.doc.docstatus !== 0) return;"
        original = script.script
        for handler in ("before_save", "after_save"):
            signature = f"    {handler}(frm) {{"
            if f"{signature}\n{guard}" not in script.script:
                script.script = script.script.replace(signature, f"{signature}\n{guard}", 1)
        if script.script != original:
            script.save(ignore_permissions=True)
