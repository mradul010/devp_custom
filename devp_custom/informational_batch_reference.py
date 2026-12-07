from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import escape_html, formatdate, getdate

from devp_custom.submitted_sales import (
    INFORMATIONAL_BATCH,
    batch_details,
    set_batch_dates,
    validate_batch_reference,
)


REFERENCES = "custom_informational_batch_references"
DETAIL_FIELDS = ("batch_no", "manufacturing_date", "expiry_date")


def validate_references(doc, method=None):
    if not doc.meta.has_field(REFERENCES):
        return

    previous = doc.get_doc_before_save()
    old_rows = {ref.name: ref for ref in previous.get(REFERENCES, [])} if previous else {}
    old_items = {row.name: row.item_code for row in previous.items} if previous else {}
    submitted = bool(previous and previous.docstatus == 1)
    draft_delivery = doc.doctype == "Delivery Note" and not submitted
    items = {row.name: row for row in doc.items}
    if not submitted:
        items.update({
            row.get("__temporary_name"): row for row in doc.items if row.get("__temporary_name")
        })

    if draft_delivery:
        old_legacy = {
            row.name: (row.get(INFORMATIONAL_BATCH), row.item_code) for row in previous.items
        } if previous else {}
        for item in doc.items:
            batch_no = item.get(INFORMATIONAL_BATCH)
            if batch_no and old_legacy.get(item.name) != (batch_no, item.item_code):
                validate_batch_reference(doc, item, batch_no, batch_item_code(item))
            if batch_no and not item.serial_and_batch_bundle and not item.batch_no:
                set_batch_dates(item, batch_no)

    seen = set()
    names = set()
    for ref in list(doc.get(REFERENCES, [])):
        old = old_rows.get(ref.name)
        if ref.name in names or (not old and not ref.is_new()):
            frappe.throw(_("Invalid informational batch reference row."))
        names.add(ref.name)

        item = items.get(ref.item_row)
        if not item:
            if old and not submitted and old.item_row == ref.item_row:
                # An existing draft item was deleted.
                doc.remove(ref)
                continue
            frappe.throw(_("Select an item row on this document for each informational batch."))
        if old and old.item_row != item.name:
            frappe.throw(_("Add a new informational batch reference to move it to another item row."))

        ref.item_row = item.name
        ref.item_row_number = item.idx
        key = (ref.item_row, ref.batch_no)
        if key in seen:
            frappe.throw(_("Row {0}: Batch {1} already has an informational reference.").format(
                item.idx, frappe.bold(ref.batch_no)
            ))
        seen.add(key)

        new_batch = not old or ref.batch_no != old.batch_no
        if ref.batch_no and (new_batch or old_items.get(item.name) != item.item_code):
            # A batch-managed item uses its own batches. Other items can reference an
            # enabled Batch for documentation without creating a stock allocation.
            batch = validate_batch_reference(doc, item, ref.batch_no, batch_item_code(item))
            if new_batch and doc.doctype == "Delivery Note":
                for field in DETAIL_FIELDS[1:]:
                    retained = draft_delivery and old and ref.get_value(field) == old.get_value(field)
                    if not ref.get(field) or retained:
                        ref.set(field, batch.get(field))

        if ref.manufacturing_date and ref.expiry_date and getdate(ref.manufacturing_date) > getdate(ref.expiry_date):
            frappe.throw(_("Row {0}: Batch Manufacturing Date must be on or before Batch Expiry Date.").format(
                item.idx
            ))

    # Keep the existing Delivery Note item-grid informational selector in sync
    # with the authoritative reference rows.  This is deliberately separate
    # from the physical batch_no and serial_and_batch_bundle fields.
    if doc.doctype == "Delivery Note":
        refs_by_item = defaultdict(list)
        for ref in doc.get(REFERENCES, []):
            if ref.get("item_row") and ref.get("batch_no"):
                refs_by_item[ref.item_row].append(ref)
        for item in doc.items:
            refs = refs_by_item.get(item.name, [])
            if not refs:
                continue
            batches = {ref.batch_no for ref in refs}
            if item.get(INFORMATIONAL_BATCH) not in batches:
                # Preserve the first reference as the row's primary display
                # value when the previous scalar was replaced or stale.
                item.set(INFORMATIONAL_BATCH, refs[0].batch_no)

    if submitted:
        current = doc.get(REFERENCES, [])
        if list(old_rows) != [ref.name for ref in current] or any(
            ref.get_value(field) != old_rows[ref.name].get_value(field)
            for ref in current for field in DETAIL_FIELDS
        ):
            doc.check_permission("submit")


def batch_item_code(item):
    if frappe.get_cached_value("Item", item.item_code, "has_batch_no"):
        return item.item_code


def references_by_item(doc, *, include_legacy=False):
    by_item = defaultdict(dict)
    for ref in doc.get(REFERENCES, []):
        by_item[ref.item_row][ref.batch_no] = {field: ref.get(field) for field in DETAIL_FIELDS}
    if include_legacy:
        for row in doc.items:
            if batch_no := row.get(INFORMATIONAL_BATCH):
                if batch_no not in by_item[row.name]:
                    by_item[row.name][batch_no] = batch_details(batch_no)
    return by_item


def copy_delivery_note_references(doc, method, source):
    if source.doctype != "Delivery Note" or not doc.meta.has_field(REFERENCES):
        return

    references = references_by_item(source, include_legacy=True)
    source_items = {row.name: row for row in source.items}
    existing = {(ref.item_row, ref.batch_no) for ref in doc.get(REFERENCES, [])}
    for row in doc.items:
        if row.delivery_note != source.name or row.dn_detail not in references:
            continue
        source_item = source_items.get(row.dn_detail)
        if not source_item or source_item.item_code != row.item_code:
            continue
        if not row.name:
            # Keep the mapper's temporary row ID through Desk sync and direct API insert.
            row.name = "new-sales-invoice-item-" + row.get("__temporary_name")
        row_id = row.name
        if row.is_new():
            row.__temporary_name = row_id
        for batch_no, details in references[row.dn_detail].items():
            if (row_id, batch_no) not in existing:
                doc.append(REFERENCES, dict(details, item_row=row_id, item_row_number=row.idx))
                existing.add((row_id, batch_no))


def prepare_print_references(doc, method=None, print_settings=None):
    if not doc.meta.has_field(REFERENCES):
        return
    references = references_by_item(doc, include_legacy=doc.doctype == "Delivery Note")
    if not any(references.values()):
        return
    if doc.doctype == "Delivery Note":
        # Present legacy single references in the same print table. This is a print
        # document only; there is no write to the item or reference records.
        saved = {(ref.item_row, ref.batch_no) for ref in doc.get(REFERENCES, [])}
        for item in doc.items:
            batch_no = item.get(INFORMATIONAL_BATCH)
            if batch_no and (item.name, batch_no) not in saved:
                details = references[item.name][batch_no]
                doc.append(REFERENCES, dict(details, item_row=item.name, item_row_number=item.idx))

    # Classic layouts such as GST Tax Invoice select their columns explicitly.
    # Put the references with the item description when the layout omits the table.
    from frappe.printing.doctype.print_format.classic_converter import is_classic_layout
    from frappe.www.printview import get_print_format_doc

    print_format = get_print_format_doc(None, doc.meta)
    if not print_format or print_format.custom_format or not is_classic_layout(print_format.format_data):
        return
    fields = {field.get("fieldname"): field for field in frappe.parse_json(print_format.format_data)}
    columns = fields.get("items", {}).get("visible_columns", [])
    if (REFERENCES in fields and not fields[REFERENCES].get("print_hide")) or not any(
        col.get("fieldname") == "description" and not col.get("print_hide") for col in columns
    ):
        return

    for item in doc.items:
        if not references[item.name]:
            continue
        lines = []
        for ref in references[item.name].values():
            values = [(_("Batch Number"), ref["batch_no"])]
            for field, label in (
                ("manufacturing_date", _("Batch Manufacturing Date")),
                ("expiry_date", _("Batch Expiry Date")),
            ):
                if ref[field]:
                    values.append((label, formatdate(ref[field])))
            lines.append(" · ".join(f"{escape_html(label)}: {escape_html(value)}" for label, value in values))
        html = "<div><strong>{}</strong><br>{}</div>".format(
            escape_html(_("Informational Batch References")), "<br>".join(lines)
        )
        description = item.description or ""
        if not description.endswith(html):
            item.description = description + html
