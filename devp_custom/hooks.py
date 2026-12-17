# -*- coding: utf-8 -*-
from __future__ import annotations

app_name = "devp_custom"
app_title = "Devp Custom"
app_publisher = "Mradul Mishra"
app_description = "Devp Custom"
app_email = "mradulmishra010@gmail.com"
app_license = "mit"

after_sync = after_migrate = "devp_custom.submitted_sales_setup.install"

fixtures = [
    # ship your custom doctypes
    {"dt": "DocType", "filters": [["name", "in", ["Item Customer Info", "Item Customer Mapping"]]]},
    # ship their permissions, if any
    {"dt": "Custom DocPerm", "filters": [["parent", "in", ["Item Customer Info", "Item Customer Mapping"]]]},
    # ship their fields if they’re custom on standard doctypes
    "Custom Field",
    # ship your client scripts if you rely on them
    "Client Script",
]

# ---------------------------------------------------------------------
# Client Scripts
# ---------------------------------------------------------------------
doctype_js = {
    "Item": "public/js/item_client.js",
    "Sales Order": [
        "public/js/sales_invoice_item.js",   # unified last-price popup (handles SO Item)
        "public/js/mapping_on_rate_change.js",
    ],
    "Quotation": [
        "public/js/quotation_item_last_prices.js",
        "public/js/mapping_on_rate_change.js",
    ],
    "Sales Invoice": [
        "public/js/sales_invoice_item.js",
        "public/js/submitted_sales.js",
        "public/js/submitted_payment_schedule.js",
        "public/js/sales_invoice_batch_size.js",
        "public/js/mapping_on_rate_change.js",
    ],
    "Delivery Note": [
        "public/js/submitted_sales.js",
        "public/js/sales_invoice_item.js",   # unified last-price popup (handles DN Item)
    ],
}

extend_doctype_class = dict.fromkeys(
    ("Sales Invoice", "Delivery Note"), "devp_custom.submitted_sales.SubmittedTransport"
)

# ---------------------------------------------------------------------
# Server Hooks
# ---------------------------------------------------------------------
doc_events = {
    "*": {"before_update_after_submit": "devp_custom.submitted_payment_schedule.preserve_other_payment_schedules"},
    # Item code auto-generation
    "Item": {
        "before_insert": "devp_custom.api.assign_item_code_before_insert",
        "on_submit": "devp_custom.api.auto_set_item_code_on_submit",
    },

    # Batch-size warning (non-blocking) on SI validate
    "Work Order": {
        "validate": "devp_custom.api.validate_work_order_batch_size",
    },
    "Sales Invoice": {
        "onload": [
            "devp_custom.submitted_sales.load_batch_allocations",
            "devp_custom.submitted_payment_schedule.load_payment_schedule_state",
        ],
        "after_mapping": "devp_custom.informational_batch_reference.copy_delivery_note_references",
        "before_print": [
            "devp_custom.submitted_sales.show_posted_batches_in_print",
            "devp_custom.informational_batch_reference.prepare_print_references",
        ],
        "before_update_after_submit": [
            "devp_custom.submitted_sales.validate_submitted_edit",
            "devp_custom.informational_batch_reference.validate_references",
            "devp_custom.submitted_payment_schedule.validate_payment_schedule_update",
        ],
        "autoname": "devp_custom.sales_invoice.autoname",
        # keep your existing validate and add the manual-name validator
        "validate": [
            "devp_custom.api.validate_sales_invoice_batch_size",
            "devp_custom.informational_batch_reference.validate_references",
        ],
        "before_save": [
            "devp_custom.submitted_sales.apply_customer_item_names",
            "devp_custom.submitted_sales.set_draft_batch_dates",
        ],
        # Availability control (affects stock only when update_stock=1)
        "before_submit": [
            "devp_custom.api.validate_available_qty",
            "devp_custom.submitted_sales.set_draft_batch_dates",
        ],
        "on_submit": "devp_custom.api.consume_available_qty",
        "on_cancel": "devp_custom.api.revert_available_qty",
    },

    # Apply customer item names
    "Sales Order": {
        "before_save": "devp_custom.submitted_sales.apply_customer_item_names",
    },
    "Quotation": {
        "before_save": "devp_custom.api.apply_customer_item_names",
    },

    # Delivery Note moves stock, so always apply availability control
    "Delivery Note": {
        "before_save": "devp_custom.submitted_sales.set_draft_batch_dates",
        "onload": "devp_custom.submitted_sales.load_batch_allocations",
        "before_print": [
            "devp_custom.submitted_sales.show_posted_batches_in_print",
            "devp_custom.informational_batch_reference.prepare_print_references",
        ],
        "validate": "devp_custom.informational_batch_reference.validate_references",
        "before_update_after_submit": [
            "devp_custom.submitted_sales.validate_submitted_edit",
            "devp_custom.informational_batch_reference.validate_references",
        ],
        "before_submit": [
            "devp_custom.submitted_sales.route_available_batch_references",
            "devp_custom.api.validate_available_qty",
            "devp_custom.submitted_sales.validate_delivery_note_batch_allocation",
            "devp_custom.submitted_sales.set_draft_batch_dates",
        ],
        "on_submit": "devp_custom.api.consume_available_qty",
        "on_cancel": "devp_custom.api.revert_available_qty",
        
    },
}

# (Leave the rest of the autogenerated hook placeholders commented)
