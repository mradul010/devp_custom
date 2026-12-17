import frappe
from frappe import _
from frappe.utils import flt, get_datetime, getdate


DOCTYPE_ITEMS = {"Sales Invoice": "Sales Invoice Item", "Delivery Note": "Delivery Note Item"}
TRANSPORT_FIELDS = (
    "transporter", "transporter_name", "gst_transporter_id", "driver", "driver_name",
    "lr_no", "lr_date", "vehicle_no", "distance", "mode_of_transport", "gst_vehicle_type",
)
BATCH_DATES = {
    "batch_manufacturing_date": "manufacturing_date",
    "batch_expiry_date": "expiry_date",
}
INFORMATIONAL_BATCH = "custom_informational_batch_no"


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_delivery_note_batch_no(doctype, txt, searchfield, start, page_len, filters):
    """Return Delivery Note batches using only the custom available allowance.

    This is a dropdown query, not stock posting or transaction validation.
    It intentionally does not call ERPNext's physical-stock batch query,
    because this independent allowance is the sole quantity condition for the
    dropdown. ERPNext still validates and posts actual stock when the Delivery
    Note is saved/submitted.
    """
    if isinstance(filters, str):
        filters = frappe.parse_json(filters)
    filters = filters or {}

    # The standard query needs the child-row item context.  Returning no rows
    # is preferable to allowing a parent-document or incomplete context to
    # broaden the batch search.
    if not filters.get("item_code"):
        return []

    query_filters = {
        "item": filters["item_code"],
        "disabled": 0,
        "available_batch_qty": [">", 0],
    }

    # Retain the standard expiry behaviour, but do not impose stock-ledger or
    # physical-stock quantity filtering on this custom selection list.
    if not filters.get("include_expired_batches") and filters.get("posting_date"):
        expiry_filters = [
            ["Batch", "expiry_date", ">=", filters["posting_date"]],
            ["Batch", "expiry_date", "is", "not set"],
        ]
    else:
        expiry_filters = None

    if txt:
        query_filters["name"] = ["like", f"%{txt}%"]

    rows = frappe.get_list(
        "Batch",
        filters=query_filters,
        or_filters=expiry_filters,
        fields=["name", "available_batch_qty", "manufacturing_date", "expiry_date"],
        order_by="name asc",
        start=start,
        page_length=page_len,
        ignore_permissions=False,
    )
    return [
        (row.name, row.available_batch_qty, row.manufacturing_date, row.expiry_date)
        for row in rows
    ]


def apply_customer_item_names(doc, method=None):
    """Apply customer item mappings only while a transaction is editable.

    A submitted invoice may intentionally override the line Item Name.  The
    mapping helper must not replace that document value during update-after-submit.
    """
    if doc.docstatus == 1:
        return
    from devp_custom.api import apply_customer_item_names as apply_mapping
    return apply_mapping(doc, method)


def route_available_batch_references(doc, method=None):
    """Keep allowance-only Delivery Note batches out of physical stock posting.

    The custom batch dropdown is intentionally driven by ``available_batch_qty``.
    A selected batch can therefore have no warehouse stock.  Such a selection is
    an informational reference; leaving it in ``batch_no`` would make ERPNext's
    Serial and Batch Bundle validator post it physically and raise a legitimate
    negative-stock error.  Batches with physical stock are left untouched.
    """
    if doc.doctype != "Delivery Note":
        return

    action = getattr(doc, "_action", None)
    is_draft = doc.docstatus == 0
    is_submitting = doc.docstatus == 1 and action == "submit"
    if not (is_draft or is_submitting):
        return
    # The reference selector lives on Delivery Note Item, not on the parent
    # Delivery Note.  Checking the parent meta here made this function return
    # before routing the allowance-only batch out of the physical stock path.
    if not frappe.get_meta("Delivery Note Item").has_field(INFORMATIONAL_BATCH):
        return

    from erpnext.stock.doctype.batch.batch import get_batch_qty

    # A normal Desk user selects the allowance batch in the existing Batch
    # column; there is no second hidden server operation.  For a draft whose
    # rows are exclusively allowance-only (and have no physical bundle), mark
    # the document as the explicit non-stock mode so the subsequent Submit
    # request follows the same path as the tested backend workflow.
    if doc.docstatus == 0 and not doc.get("custom_informational_only"):
        candidate_rows = [row for row in doc.items if row.get("batch_no")]
        can_auto_mark = bool(candidate_rows) and not any(
            row.get("serial_and_batch_bundle") for row in doc.items
        )
        for row in candidate_rows:
            required = flt(row.get("stock_qty") or row.get("qty"))
            physical = flt(get_batch_qty(row.batch_no, row.warehouse)) if row.get("warehouse") else 0
            allowance = flt(frappe.db.get_value("Batch", row.batch_no, "available_batch_qty"))
            if physical >= required or allowance < required:
                can_auto_mark = False
                break
        if can_auto_mark:
            doc.set("custom_informational_only", 1)

    for row in doc.items:
        batch_no = row.get("batch_no")
        if not batch_no or not row.get("warehouse"):
            continue

        if doc.get("custom_informational_only"):
            required = flt(row.get("stock_qty") or row.get("qty"))
            allowance = flt(frappe.db.get_value("Batch", batch_no, "available_batch_qty"))
            if allowance < required:
                frappe.throw(_(
                    "Insufficient Available Batch Qty for Batch '{0}'. "
                    "Available: {1}, Required: {2}."
                ).format(batch_no, allowance, required), title=_("Insufficient Available Batch Quantity"))
            row.set(INFORMATIONAL_BATCH, batch_no)
            row.set("batch_no", None)
            row.set("serial_and_batch_bundle", None)
            row.set("use_serial_batch_fields", 0)
            set_batch_dates(row, batch_no)
            continue

        required = flt(row.get("stock_qty") or row.get("qty"))
        physical_qty = flt(get_batch_qty(batch_no, row.warehouse))
        if physical_qty >= required:
            continue

        allowance = flt(frappe.db.get_value("Batch", batch_no, "available_batch_qty"))
        if allowance < required:
            frappe.throw(_(
                "Insufficient Available Batch Qty for Batch '{0}'. "
                "Available: {1}, Required: {2}."
            ).format(batch_no, allowance, required), title=_("Insufficient Available Batch Quantity"))

        row.set(INFORMATIONAL_BATCH, batch_no)
        row.set("batch_no", None)
        # Keep the informational allowance separate from the physical stock
        # allocation.  A legitimate bundle may already contain a different
        # physical batch (for example one selected from a Pick List); preserve
        # that bundle instead of deleting it.
        bundle = row.get("serial_and_batch_bundle")
        bundle_batches = set()
        if bundle:
            bundle_batches = set(
                frappe.get_all(
                    "Serial and Batch Entry",
                    filters={"parent": bundle, "batch_no": ("is", "set")},
                    pluck="batch_no",
                )
            )

        if bundle_batches - {batch_no}:
            row.set("use_serial_batch_fields", 0)
            set_batch_dates(row, batch_no)
            continue

        # A stock Delivery Note still needs a real physical bundle.  Do not
        # let it proceed to Stock Ledger Entry creation with neither a batch
        # nor a bundle: that only moves the failure from negative-batch stock
        # to ERPNext's mandatory Serial/Batch Bundle validation.
        if is_submitting:
            frappe.throw(_(
                "Batch '{0}' has Available Batch Qty but no physical stock "
                "allocation for Item {1}. Select a physical batch or create "
                "the required stock receipt/reconciliation before submitting."
            ).format(batch_no, row.item_code), title=_("Physical Batch Allocation Required"))

        # Draft-only references must not leave a local bundle containing the
        # allowance batch, because that bundle would be posted as physical
        # stock if the row is later submitted without a valid allocation.
        if bundle:
            row.set("serial_and_batch_bundle", None)

        # ERPNext auto-picks an outward bundle when this flag remains enabled
        # even with no batch_no. Disable that draft-only physical path.
        row.set("use_serial_batch_fields", 0)
        set_batch_dates(row, batch_no)


def validate_delivery_note_batch_allocation(doc, method=None):
    """Keep allowance-only references out of newly-created physical bundles.

    Runs after ERPNext's normal Delivery Note validation, which may create a
    draft bundle from a Pick List, and before ``on_submit`` posts stock. Only
    an unsubmitted bundle whose entries contain the informational Batch is
    detached. Existing physical bundles with different batches are preserved.
    """
    if doc.doctype != "Delivery Note":
        return
    action = getattr(doc, "_action", None)
    if not (doc.docstatus == 0 or (doc.docstatus == 1 and action == "submit")):
        return

    for row in doc.items:
        informational = row.get(INFORMATIONAL_BATCH)
        if not informational:
            continue

        bundle = row.get("serial_and_batch_bundle")
        if not bundle:
            row.set("use_serial_batch_fields", 0)
            continue

        bundle_docstatus = frappe.db.get_value("Serial and Batch Bundle", bundle, "docstatus")
        if bundle_docstatus not in (0, None):
            continue

        entries = frappe.get_all(
            "Serial and Batch Entry",
            filters={"parent": bundle},
            pluck="batch_no",
        )
        # If the bundle also contains another batch, that other batch is the
        # legitimate physical allocation and must remain attached.  Detach
        # only a draft bundle made exclusively from the informational batch.
        if informational not in entries or any(batch != informational for batch in entries):
            continue

        row.set("serial_and_batch_bundle", None)
        row.set("use_serial_batch_fields", 0)


def batch_reference_field(doc, row):
    if not row.item_code:
        return None
    if row.get(INFORMATIONAL_BATCH):
        return INFORMATIONAL_BATCH
    if doc.doctype == "Sales Invoice" and frappe.get_cached_value("Item", row.item_code, "has_batch_no"):
        return "batch_no"
    return INFORMATIONAL_BATCH


def batch_details(batch_no):
    batch = get_batch(batch_no) or {}
    return {"batch_no": batch_no, **{source: batch.get(source) for source in BATCH_DATES.values()}}


def informational_batch_details(row, primary_field):
    details = []
    seen = set()
    for field in (primary_field, INFORMATIONAL_BATCH, "batch_no"):
        batch_no = row.get(field) if field else None
        if not batch_no or batch_no in seen:
            continue
        if field == "batch_no" and not get_batch(batch_no):
            # The print hook may already have replaced this with a labelled value.
            continue
        seen.add(batch_no)
        details.append({"fieldname": field, **batch_details(batch_no)})
    return details


def has_reported_transport(doc):
    return doc.get("ewaybill") or doc.get("irn")


class SubmittedTransport:
    def _informational_only_delivery(self):
        return self.doctype == "Delivery Note" and bool(self.get("custom_informational_only"))

    def validate(self):
        if self._informational_only_delivery():
            if self.get("is_return") or self.get("packed_items"):
                frappe.throw(_(
                    "Informational-only Delivery Notes cannot be returns or contain packed items."
                ))
            if any(row.get("against_sales_order") or row.get("against_pick_list") for row in self.items):
                frappe.throw(_(
                    "Informational-only Delivery Notes cannot be linked to a Sales Order or Pick List."
                ))
            if any(row.get("serial_and_batch_bundle") for row in self.items):
                frappe.throw(_(
                    "Informational-only Delivery Notes cannot contain a Serial and Batch Bundle."
                ))
        # Run before ERPNext's Delivery Note validation creates/validates the
        # Serial and Batch Bundle.  This is deliberately limited to drafts;
        # submitted physical corrections use the existing amendment workflow.
        if self.doctype == "Delivery Note":
            route_available_batch_references(self)
        result = super().validate()
        if self.doctype == "Delivery Note":
            validate_delivery_note_batch_allocation(self)
        return result

    def update_stock_ledger(self, *args, **kwargs):
        if self._informational_only_delivery():
            return
        return super().update_stock_ledger(*args, **kwargs)

    def make_gl_entries(self, *args, **kwargs):
        if self._informational_only_delivery():
            return
        return super().make_gl_entries(*args, **kwargs)

    def repost_future_sle_and_gle(self, *args, **kwargs):
        if self._informational_only_delivery():
            return
        return super().repost_future_sle_and_gle(*args, **kwargs)

    def set_fetch_from_value(self, doctype, df, values):
        # Do not let unrelated updates refresh reported values from Supplier or Driver.
        previous = self.get_doc_before_save()
        if (
            previous
            and previous.docstatus == 1
            and has_reported_transport(previous)
            and df.fieldname in TRANSPORT_FIELDS
        ):
            return
        return super().set_fetch_from_value(doctype, df, values)


def get_batch(batch_no):
    return frappe.get_cached_value(
        "Batch", batch_no, ("item", "manufacturing_date", "expiry_date", "disabled"), as_dict=True
    )


def bundle_batches(bundles):
    result = {}
    if bundles:
        for entry in frappe.get_all(
            "Serial and Batch Entry",
            filters={"parent": ("in", bundles), "batch_no": ("is", "set")},
            fields=["parent", "batch_no"],
        ):
            result.setdefault(entry.parent, set()).add(entry.batch_no)
    return result


def batch_allocations(doc):
    """Resolve posted batches by voucher detail, including linked deliveries and returns."""
    references = {row.name: {(doc.doctype, doc.name, row.name)} for row in doc.items}
    packed_rows = set()
    for packed in doc.get("packed_items", []):
        if packed.parent_detail_docname in references:
            packed_rows.add(packed.parent_detail_docname)
            references[packed.parent_detail_docname].add((doc.doctype, doc.name, packed.name))
    linked = {}
    for row in doc.items:
        if doc.doctype == "Sales Invoice":
            links = (
                ("Delivery Note", row.delivery_note, row.dn_detail),
                ("Sales Invoice", doc.return_against, row.sales_invoice_item),
            )
        else:
            links = (
                ("Sales Invoice", row.against_sales_invoice, row.si_detail),
                ("Delivery Note", doc.return_against, row.dn_detail),
            )
        for doctype, voucher, detail in links:
            if voucher and (doctype == "Delivery Note" or doc.is_return or (
                doc.doctype == "Delivery Note" and frappe.get_cached_value("Sales Invoice", voucher, "update_stock")
            )):
                linked.setdefault(row.name, set()).add((doctype, voucher))
                if detail:
                    references[row.name].add((doctype, voucher, detail))

    # An invoice can also be delivered later, with the link stored on the Delivery Note.
    if doc.doctype == "Sales Invoice" and references:
        for row in frappe.get_all(
            "Delivery Note Item",
            filters={"si_detail": ("in", list(references)), "docstatus": 1},
            fields=["name", "parent", "si_detail"],
        ):
            references[row.si_detail].add(("Delivery Note", row.parent, row.name))
            linked.setdefault(row.si_detail, set()).add(("Delivery Note", row.parent))

    keys = set().union(*references.values())
    ledger = {}
    bundles = {row.serial_and_batch_bundle for row in doc.items if row.serial_and_batch_bundle}
    if keys:
        for entry in frappe.get_all(
            "Stock Ledger Entry",
            filters={
                "voucher_no": ("in", list({key[1] for key in keys})),
                "voucher_detail_no": ("in", list({key[2] for key in keys})),
                "is_cancelled": 0,
            },
            fields=["voucher_type", "voucher_no", "voucher_detail_no", "batch_no", "serial_and_batch_bundle"],
        ):
            key = (entry.voucher_type, entry.voucher_no, entry.voucher_detail_no)
            if key in keys:
                ledger.setdefault(key, []).append(entry)
                if entry.serial_and_batch_bundle:
                    bundles.add(entry.serial_and_batch_bundle)

    entries = bundle_batches(list(bundles))
    allocations = {}
    for row in doc.items:
        if doc.doctype == "Delivery Note":
            stock_voucher = row.name in packed_rows or frappe.get_cached_value("Item", row.item_code, "is_stock_item")
        else:
            stock_voucher = doc.update_stock
        own_key = (doc.doctype, doc.name, row.name)
        postings = ledger.get(own_key) or [
            entry for key in references[row.name] - {own_key} for entry in ledger.get(key, ())
        ]
        locked = bool(stock_voucher or postings or row.name in linked or row.serial_and_batch_bundle)
        if not locked:
            continue

        posted = set()
        for entry in postings:
            batches = entries.get(entry.serial_and_batch_bundle)
            if batches:
                posted.update(batches)
            elif entry.batch_no:
                posted.add(entry.batch_no)
        if not posted and (stock_voucher or row.serial_and_batch_bundle):
            posted.update(entries.get(row.serial_and_batch_bundle, ()))
            if not posted and row.batch_no and stock_voucher:
                posted.add(row.batch_no)
        vouchers = {(entry.voucher_type, entry.voucher_no) for entry in postings}
        if not vouchers:
            if stock_voucher:
                vouchers.add((doc.doctype, doc.name))
            else:
                vouchers.update(linked.get(row.name, ()))
        allocations[row.name] = frappe._dict(batches=sorted(posted), vouchers=sorted(vouchers))
    return allocations


def load_batch_allocations(doc, method=None):
    if doc.docstatus != 1:
        if doc.doctype == "Delivery Note" and doc.docstatus == 0:
            legacy_details = {
                row.name: [{"fieldname": INFORMATIONAL_BATCH, **batch_details(row.get(INFORMATIONAL_BATCH))}]
                for row in doc.items if row.get(INFORMATIONAL_BATCH)
            }
            if legacy_details:
                doc.set_onload("devp_informational_batch_details", legacy_details)
        return
    data = {}
    informational = {}
    reference_details = {}
    allocations = batch_allocations(doc)
    for row in doc.items:
        allocation = allocations.get(row.name)
        if allocation is None:
            if row.item_code:
                field = batch_reference_field(doc, row)
                informational[row.name] = field
                details = informational_batch_details(row, field)
                if doc.doctype == "Delivery Note" and doc.meta.has_field(
                    "custom_informational_batch_references"
                ):
                    details.extend(
                        {
                            "fieldname": INFORMATIONAL_BATCH,
                            "batch_no": ref.batch_no,
                            "manufacturing_date": ref.manufacturing_date,
                            "expiry_date": ref.expiry_date,
                        }
                        for ref in doc.get("custom_informational_batch_references", [])
                        if ref.item_row == row.name
                        and ref.batch_no
                        and ref.batch_no not in {detail["batch_no"] for detail in details}
                    )
                reference_details[row.name] = details
                set_batch_dates(row, details[0]["batch_no"] if details else None)
            continue
        batches = allocation.batches
        set_batch_dates(row, batches[0] if len(batches) == 1 else None)
        # Stock items are treated as allocation candidates even when an
        # informational-only Delivery Note intentionally has no SLE/bundle.
        # In that case the scalar informational reference is still the
        # authoritative display source after reload.
        if doc.doctype == "Delivery Note" and not batches and row.get(INFORMATIONAL_BATCH):
            reference_details[row.name] = [
                {"fieldname": INFORMATIONAL_BATCH, **batch_details(row.get(INFORMATIONAL_BATCH))}
            ]
            set_batch_dates(row, row.get(INFORMATIONAL_BATCH))
        # A Delivery Note may have both a posted physical allocation and
        # independent informational references.  Keep the two sources
        # separate while loading the submitted form; physical allocation
        # dates must not replace the informational reference details.
        if doc.doctype == "Delivery Note" and doc.meta.has_field(
            "custom_informational_batch_references"
        ):
            refs = [
                {
                    "fieldname": INFORMATIONAL_BATCH,
                    "batch_no": ref.batch_no,
                    "manufacturing_date": ref.manufacturing_date,
                    "expiry_date": ref.expiry_date,
                }
                for ref in doc.get("custom_informational_batch_references", [])
                if ref.item_row == row.name and ref.batch_no
            ]
            if refs:
                reference_details[row.name] = refs
        elif reference := row.get(INFORMATIONAL_BATCH):
            reference_details[row.name] = [{"fieldname": INFORMATIONAL_BATCH, **batch_details(reference)}]
        data[row.name] = {
            "show": bool(batches or row.batch_no or (
                row.item_code and frappe.get_cached_value("Item", row.item_code, "has_batch_no")
            )),
            "batches": [batch_details(batch_no) for batch_no in batches],
            "vouchers": [
                {"doctype": doctype, "name": name}
                for doctype, name in allocation.vouchers
                if (doctype, name) == (doc.doctype, doc.name)
                or frappe.has_permission(doctype, "read", doc=name)
            ],
        }
    doc.set_onload("devp_batch_allocations", data)
    doc.set_onload("devp_informational_batch_rows", list(informational))
    doc.set_onload("devp_informational_batch_fields", informational)
    doc.set_onload("devp_informational_batch_details", reference_details)


def show_posted_batches_in_print(doc, method=None, print_settings=None):
    if doc.docstatus != 1:
        return
    allocations = batch_allocations(doc)
    for row in doc.items:
        if row.name in allocations and allocations[row.name].batches:
            batches = allocations[row.name].batches
            row.batch_no = ", ".join(batches)
            set_batch_dates(row, batches[0] if len(batches) == 1 else None)
        elif row.get(INFORMATIONAL_BATCH):
            details = informational_batch_details(row, INFORMATIONAL_BATCH)
            # Existing formats read this field. Label the printed value while keeping
            # the saved stock Batch No and all stock references separate.
            row.batch_no = _("Informational Batch Reference ({0})").format(
                ", ".join(detail["batch_no"] for detail in details)
            )
            set_batch_dates(row, details[0]["batch_no"] if len(details) == 1 else None)
        else:
            set_batch_dates(row, row.batch_no)


def set_batch_dates(row, batch_no):
    values = get_batch(batch_no) if batch_no else None
    for fieldname, source in BATCH_DATES.items():
        row.set(fieldname, (values or {}).get(source))


def set_draft_batch_dates(doc, method=None):
    if doc.docstatus != 0:
        return
    bundles = list({row.serial_and_batch_bundle for row in doc.items if row.serial_and_batch_bundle})
    entries = bundle_batches(bundles)
    for row in doc.items:
        batches = entries.get(row.serial_and_batch_bundle, ())
        batch_no = next(iter(batches)) if len(batches) == 1 else row.batch_no if not batches else None
        if reference := row.get(INFORMATIONAL_BATCH):
            uses_stock_batch = bool(row.serial_and_batch_bundle or row.batch_no)
            if doc.doctype == "Sales Invoice" and (doc.is_return or uses_stock_batch or doc.update_stock):
                row.set(INFORMATIONAL_BATCH, None)
            elif not (doc.is_return or uses_stock_batch):
                # Informational references never populate the stock batch field.
                # Their master dates are still safe to snapshot on the item row,
                # including for stock items on a draft Delivery Note.
                batch_no = reference
        set_batch_dates(row, batch_no)


def field_changed(doc, previous, fieldname):
    before, after = previous.get(fieldname), doc.get(fieldname)
    if not before or not after:
        return bool(before) != bool(after)
    return doc.has_value_changed(fieldname)


def validate_submitted_edit(doc, method=None):
    previous = doc.get_doc_before_save()
    if not previous or previous.docstatus != 1:
        return

    if [row.name for row in doc.items] != [row.name for row in previous.items]:
        frappe.throw(_("Submitted item rows cannot be added, removed or reordered."))

    template_changed = field_changed(doc, previous, "tc_name")
    terms_changed = field_changed(doc, previous, "terms")
    if template_changed or terms_changed:
        doc.check_permission("submit")
        if doc.tc_name and template_changed and not terms_changed:
            from erpnext.setup.doctype.terms_and_conditions.terms_and_conditions import get_terms_and_conditions

            doc.terms = get_terms_and_conditions(doc.tc_name, doc.as_dict())

    if has_reported_transport(previous) or has_reported_transport(doc):
        if any(field_changed(doc, previous, field) for field in TRANSPORT_FIELDS):
            frappe.throw(_(
                "Use Internal Transport Details for local updates. Use India Compliance actions "
                "to correct transport information reported on an e-Waybill or e-Invoice."
            ))

    allocations = batch_allocations(previous)
    for row, old_row in zip(doc.items, previous.items, strict=True):
        changed = {
            field for field in ("batch_no", INFORMATIONAL_BATCH)
            if (row.get(field) or "") != (old_row.get(field) or "")
        }
        if doc.doctype == "Delivery Note" and INFORMATIONAL_BATCH in changed:
            doc.check_permission("submit")
        if row.name in allocations:
            if changed and not (
                doc.doctype == "Delivery Note" and changed == {INFORMATIONAL_BATCH}
            ):
                frappe.throw(_(
                    "Row {0}: This batch is linked to stock. Use Posted Batch Correction to amend "
                    "the stock document."
                ).format(row.idx))
            if doc.doctype == "Delivery Note" and changed == {INFORMATIONAL_BATCH}:
                # This is an informational edit even when the row also has a
                # posted physical allocation.  Validate the selected Batch,
                # but never replace the physical batch or bundle.
                informational_batch = row.get(INFORMATIONAL_BATCH)
                item_code = (
                    row.item_code
                    if frappe.get_cached_value("Item", row.item_code, "has_batch_no")
                    else None
                )
                if informational_batch:
                    validate_batch_reference(doc, row, informational_batch, item_code)
            posted = allocations[row.name].batches
            if posted:
                set_batch_dates(row, posted[0] if len(posted) == 1 else None)
            elif doc.doctype == "Delivery Note" and changed == {INFORMATIONAL_BATCH}:
                # Stock-item rows can have an empty allocation marker when
                # submitted in informational-only mode. Preserve the dates
                # for the persisted informational reference instead of
                # clearing them as though a physical allocation changed.
                set_batch_dates(row, row.get(INFORMATIONAL_BATCH))
            else:
                set_batch_dates(row, None)
        else:
            field = batch_reference_field(previous, old_row)
            if changed.difference({field}):
                frappe.throw(_("Row {0}: Use the informational batch editor for this item.").format(row.idx))
            batch_no = row.get(field) if field else None
            if changed and batch_no:
                validate_batch_reference(doc, row, batch_no, old_row.item_code if field == "batch_no" else None)
            # Selecting a different batch refreshes its master dates.  If only
            # an informational date was corrected, preserve that authorized
            # correction instead of overwriting it during update-after-submit.
            if changed:
                details = informational_batch_details(row, field)
                set_batch_dates(row, details[0]["batch_no"] if details else None)


@frappe.whitelist()
def correct_submitted_delivery_note_batch(
    delivery_note: str,
    item_row: str,
    old_batch: str,
    new_batch: str,
    modified: str | None = None,
):
    """Cancel and amend one submitted Delivery Note with a new physical Batch.

    The operation deliberately uses the normal document lifecycle.  Cancelling
    the original reverses its stock and bundle allocation; submitting the
    amendment creates a fresh bundle and posts the replacement batch.  Any
    exception rolls back the request transaction.
    """
    doc = frappe.get_doc("Delivery Note", delivery_note)
    doc.check_permission("read")
    doc.check_permission("cancel")
    doc.check_permission("amend")
    if doc.docstatus != 1:
        frappe.throw(_("Delivery Note {0} must be submitted.").format(delivery_note))
    if modified:
        expected_modified = get_datetime(modified)
        current_modified = get_datetime(doc.modified)
        if expected_modified != current_modified:
            frappe.logger("devp_custom").warning(
                "Physical Batch Correction concurrency conflict: %s",
                {
                    "api_method": "devp_custom.submitted_sales.correct_submitted_delivery_note_batch",
                    "delivery_note": delivery_note,
                    "expected_modified": modified,
                    "expected_type": type(modified).__name__,
                    "expected_normalized": repr(expected_modified),
                    "database_modified": doc.modified,
                    "database_type": type(doc.modified).__name__,
                    "database_normalized": repr(current_modified),
                    "item_row": item_row,
                    "old_batch": old_batch,
                    "requested_batch": new_batch,
                    "database_batch": next(
                        (item.batch_no for item in doc.items if item.name == item_row), None
                    ),
                },
            )
            frappe.throw(_("The Delivery Note has changed. Reload it and try again."))
    if not isinstance(old_batch, str) or not isinstance(new_batch, str):
        frappe.throw(_("Physical Batch correction requires Batch IDs, not Batch objects."))
    old_batch = old_batch.strip()
    new_batch = new_batch.strip()
    if not new_batch or new_batch == old_batch:
        frappe.throw(_("Select a different physical Batch."))

    row = next((item for item in doc.items if item.name == item_row), None)
    if not row:
        frappe.throw(_("The selected Delivery Note Item row no longer exists."))
    if not row.warehouse:
        frappe.throw(_("Row {0}: Warehouse is required for a physical Batch correction.").format(row.idx))

    allocations = batch_allocations(doc)
    allocation = allocations.get(row.name)
    if not allocation:
        frappe.throw(_("Row {0}: No posted stock allocation was found.").format(row.idx))
    posted_batches = allocation.batches or []
    if len(posted_batches) != 1 or posted_batches[0] != old_batch:
        frappe.throw(_("The Delivery Note has changed. Reload it and try again."))
    external = [voucher for voucher in allocation.vouchers if voucher != (doc.doctype, doc.name)]
    if external:
        frappe.throw(_(
            "Row {0}: This stock allocation is linked to another document. Resolve linked documents first."
        ).format(row.idx))

    batch = validate_batch_reference(doc, row, new_batch, row.item_code)
    from erpnext.stock.doctype.batch.batch import get_batch_qty

    available = flt(get_batch_qty(new_batch, row.warehouse))
    required = flt(row.stock_qty or row.qty)
    if available < required:
        frappe.throw(_(
            "Row {0}: Batch {1} has only {2} available in {3}; {4} is required."
        ).format(row.idx, new_batch, available, row.warehouse, required))

    # Standard cancel/amend/submit lifecycle.  Do not db_set any stock or
    # bundle records directly; ERPNext creates and cancels those records.
    original_name = doc.name
    doc.cancel()
    amended = frappe.copy_doc(doc)
    amended.name = None
    amended.amended_from = original_name
    amended.docstatus = 0
    amended.flags.ignore_validate_update_after_submit = True
    target = next(item for item in amended.items if item.name == item_row or item.idx == row.idx)
    target.batch_no = new_batch
    target.serial_and_batch_bundle = None
    target.batch_manufacturing_date = batch.manufacturing_date
    target.batch_expiry_date = batch.expiry_date
    amended.insert()
    amended.submit()
    amended.reload()
    corrected = next(item for item in amended.items if item.idx == row.idx)
    return {
        "name": amended.name,
        "amended_from": original_name,
        "batch_no": corrected.batch_no,
        "serial_and_batch_bundle": corrected.serial_and_batch_bundle,
        "batch_manufacturing_date": corrected.batch_manufacturing_date,
        "batch_expiry_date": corrected.batch_expiry_date,
    }


def validate_batch_reference(doc, row, batch_no, item_code):
    batch = get_selectable_batch(batch_no)
    if batch.disabled:
        frappe.throw(_("Row {0}: Select an enabled Batch.").format(row.idx))
    if item_code and batch.item != item_code:
        frappe.throw(_("Row {0}: Select an enabled batch belonging to Item {1}.").format(row.idx, item_code))
    if not doc.is_return and batch.expiry_date and getdate(batch.expiry_date) < getdate(doc.posting_date):
        frappe.throw(_("Row {0}: The batch was expired on the posting date.").format(row.idx))
    return batch


def get_selectable_batch(batch_no):
    batch = frappe.get_doc("Batch", batch_no)
    if not batch.has_permission("read"):
        batch.check_permission("select")
    return batch


@frappe.whitelist()
def get_batch_dates(batch_no: str | None = None, bundle: str | None = None):
    if bundle:
        frappe.get_doc("Serial and Batch Bundle", bundle).check_permission("read")
        batches = bundle_batches([bundle]).get(bundle, set())
        if len(batches) > 1:
            return {}
        if batches:
            batch_no = next(iter(batches))
    if not batch_no:
        return {}
    # Desk users with Batch Select can choose a batch without opening its master.
    batch = get_selectable_batch(batch_no)
    return {field: batch.get(field) for field in BATCH_DATES.values()}
