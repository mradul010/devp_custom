(() => {
    const allocations = (frm) => frm.doc.__onload?.devp_batch_allocations || {};
    const informational_rows = (frm) => frm.doc.__onload?.devp_informational_batch_rows || [];
    const stored_reference = "custom_informational_batch_no";
    const reference_table = "custom_informational_batch_references";
    const reference_field = (frm, row) => frm.doc.__onload?.devp_informational_batch_fields?.[row.name] ||
        (row[stored_reference] ? stored_reference : "batch_no");
    const date = (value) => value ? frappe.datetime.str_to_user(value) : "";
    const escape = frappe.utils.escape_html;
    const informational_query = (doc, cdt, cdn) => {
        const row = locals[cdt]?.[cdn];
        return {
            filters: {
                item: row?.item_code || "",
                disabled: 0,
            },
        };
    };
    const physical_batch_query = (doc, cdt, cdn) => {
        // Always resolve the Item row from the child-table context.  The
        // parent Delivery Note has no item_code field.
        const row = (cdt && cdn && locals[cdt]?.[cdn]) ||
            doc.items?.find((item) => item.name === cdn) ||
            (doc.items?.length === 1 ? doc.items[0] : null);
        if (!row?.item_code) {
            // Do not invoke ERPNext's query with an incomplete row; its
            // controller throws "Please enter Item Code to get batch no".
            return { filters: { name: "__missing_item_code__" } };
        }

        const filters = {
            item_code: row.item_code,
            posting_date: doc.posting_date || frappe.datetime.nowdate(),
        };
        if (doc.posting_time) filters.posting_time = doc.posting_time;
        if (row.warehouse) filters.warehouse = row.warehouse;
        if (doc.is_return) {
            filters.is_return = 1;
            if (doc.doctype === "Delivery Note") filters.is_inward = 1;
        }
        return {
            // Delivery Note only: retain ERPNext's stock/warehouse/date
            // eligibility, then apply devp_custom's available_batch_qty
            // dropdown restriction server-side.
            query: "devp_custom.submitted_sales.get_delivery_note_batch_no",
            filters,
        };
    };

    function posted_batch_summary(allocation, row) {
        if (!allocation.batches.length) {
            return escape(row.batch_no
                ? __("No posted batch could be confirmed for this row.")
                : __("This row has no posted batch details."));
        }
        return allocation.batches.map((batch) => {
            const details = [__("Batch No") + " " + batch.batch_no];
            if (batch.manufacturing_date) {
                details.push(__("Batch Manufacturing Date") + " " + date(batch.manufacturing_date));
            }
            if (batch.expiry_date) {
                details.push(__("Batch Expiry Date") + " " + date(batch.expiry_date));
            }
            return escape(details.join(" · "));
        }).join("<br>");
    }

    function show_batch_correction(frm) {
        const rows = frm.doc.items.filter((row) => allocations(frm)[row.name]?.show);
        const lines = rows.map((row) => {
            const allocation = allocations(frm)[row.name];
            const links = allocation.vouchers.map(({ doctype, name }) =>
                frappe.utils.get_form_link(doctype, name, true)
            );
            const context = [
                row.item_code && `${__("Item")}: ${row.item_code}`,
                row.warehouse && `${__("Warehouse")}: ${row.warehouse}`,
                row.qty != null && `${__("Qty")}: ${row.qty}`,
                row.stock_qty != null && `${__("Stock Qty")}: ${row.stock_qty}`,
                row.serial_and_batch_bundle && `${__("Bundle")}: ${row.serial_and_batch_bundle}`,
            ].filter(Boolean).join(" · ");
            return `<li>${escape(__("Row {0}", [row.idx]))} · ${escape(context)}<br>${posted_batch_summary(allocation, row)}
                ${links.length ? "<br>" + links.join(", ") : ""}</li>`;
        });
        frappe.msgprint({
            title: __("Posted Batch Correction"),
            message: `<p>${escape(__(
                "Open the stock document that posted the batch. If you have permission and ERPNext allows cancellation, cancel it and use Amend to select the correct batch and submit the replacement. Resolve linked documents through their normal workflows first."
            ))}</p><ul>${lines.join("")}</ul>`,
        });
    }

    function select_item(rows, title, action, select) {
        if (!rows.length) return;
        if (rows.length === 1) {
            select(rows[0]);
            return;
        }
        const choices = new Map(rows.map((row) => [`${row.idx} · ${row.item_code}`, row]));
        frappe.prompt({
            label: __("Item Row"),
            fieldname: "item_row",
            fieldtype: "Select",
            options: [...choices.keys()],
            reqd: 1,
        }, ({ item_row }) => {
            const row = choices.get(item_row);
            if (row) select(row);
        }, title, action);
    }

    function open_submitted_item(grid) {
        const open_row = (row) => {
            const pagination = grid.grid_pagination;
            const index = grid.data.findIndex((item) => item.name === row.name);
            if (index < 0) return;
            const page = Math.floor(index / pagination.page_length) + 1;
            if (page !== pagination.page_index) pagination.go_to_page(page);
            grid.grid_rows_by_docname[row.name]?.toggle_view(true);
        };
        select_item(grid.data, __("Edit Submitted Item"), __("Open Row"), open_row);
    }

    function lookup_batch_dates(batch_no, bundle) {
        if (!batch_no && !bundle) return Promise.resolve({});
        return frappe.xcall("devp_custom.submitted_sales.get_batch_dates", { batch_no, bundle });
    }

    function batch_name(value) {
        if (typeof value === "string") return value;
        if (value && typeof value === "object") {
            return value.batch_no || value.name || value.value || "";
        }
        return "";
    }

    async function correct_submitted_physical_batch(frm, cdt, cdn, execute = false) {
        const row = locals[cdt]?.[cdn];
        // In the explicit non-stock mode, the visible Batch column is a
        // convenience selector for the informational reference.  Never send
        // that value through the physical posted-batch correction path.
        if (
            row && frm.doctype === "Delivery Note" && frm.doc.docstatus === 1 &&
            frm.doc.custom_informational_only
        ) {
            const selected = batch_name(row.batch_no);
            if (!selected || row.__devp_informational_batch_sync) return;
            row.__devp_informational_batch_sync = true;
            try {
                await frappe.model.set_value(cdt, cdn, "custom_informational_batch_no", selected);
                await frappe.model.set_value(cdt, cdn, "batch_no", null);
                await fetch_batch_dates(frm, cdt, cdn);
                sync_delivery_batch_editor_display(frm, row);
            } finally {
                delete row.__devp_informational_batch_sync;
            }
            return;
        }
        if (!row || frm.doctype !== "Delivery Note" || frm.doc.docstatus !== 1 || row.__devp_batch_correction) {
            return fetch_batch_dates(frm, cdt, cdn);
        }
        if (frm.__devp_batch_correction_in_flight && !execute) return;
        const allocation = allocations(frm)[cdn];
        const old_batch = batch_name(allocation?.batches?.length === 1 ? allocation.batches[0] : null);
        const selected_batch = batch_name(row.batch_no);
        if (!old_batch || !selected_batch || selected_batch === old_batch) return;
        if (row.batch_no !== selected_batch) {
            row.__devp_batch_correction = true;
            await frappe.model.set_value(cdt, cdn, "batch_no", selected_batch);
            delete row.__devp_batch_correction;
        }
        const expected_modified = frm.__devp_pending_physical_batch?.modified || frm.doc.modified;

        if (!execute) {
            frm.__devp_pending_physical_batch = {
                cdt, cdn, row_name: row.name, old_batch,
                new_batch: selected_batch, modified: frm.doc.modified,
            };
            return;
        }

        frm.__devp_batch_correction_in_flight = true;
        // Keep the normal Update request from submitting the temporary client
        // value while the server performs cancel/amend/submit. The correction
        // API receives the requested batch explicitly below.
        const requested_batch = batch_name(frm.__devp_pending_physical_batch?.new_batch || row.batch_no);
        try {
            const result = await frappe.xcall(
                "devp_custom.submitted_sales.correct_submitted_delivery_note_batch",
                {
                    delivery_note: frm.doc.name,
                    item_row: row.name,
                    old_batch,
                    new_batch: requested_batch,
                    modified: expected_modified,
                }
            );
            frappe.show_alert({ message: __("Delivery Note amended successfully"), indicator: "green" });
            frappe.set_route("Form", "Delivery Note", result.name);
            frm.__devp_pending_physical_batch = null;
        } catch (error) {
            row.__devp_batch_correction = true;
            await frappe.model.set_value(cdt, cdn, "batch_no", old_batch);
            delete row.__devp_batch_correction;
            frm.__devp_batch_correction_in_flight = false;
            frm.__devp_pending_physical_batch = null;
            throw error;
        }
    }

    function install_physical_batch_save_interceptor(frm) {
        if (frm.doctype !== "Delivery Note" || frm.__devp_batch_save_interceptor) return;
        const original_save = frm.save.bind(frm);
        frm.save = function (save_action, callback, btn, on_error) {
            const pending = frm.__devp_pending_physical_batch;
            if (save_action === "Update" && pending && !frm.__devp_batch_correction_in_flight) {
                frm.__devp_batch_correction_in_flight = true;
                return correct_submitted_physical_batch(frm, pending.cdt, pending.cdn, true)
                    .then(() => callback && callback())
                    .catch((error) => {
                        frm.__devp_batch_correction_in_flight = false;
                        if (on_error) on_error(error);
                        throw error;
                    });
            }
            return original_save(save_action, callback, btn, on_error);
        };
        frm.__devp_batch_save_interceptor = true;
    }

    function edit_informational_batch(frm, row) {
        const doc = frm.doc;
        const fieldname = reference_field(frm, row);
        const reference_only = fieldname !== "batch_no";
        const filters = { disabled: 0 };
        if (!reference_only) filters.item = row.item_code;
        let dialog;
        async function update_dates() {
            if (!dialog) return;
            const batch = dialog.get_value("batch_no") || "";
            const dates = await lookup_batch_dates(batch, "");
            if ((dialog.get_value("batch_no") || "") !== batch) return;
            await dialog.set_value("batch_manufacturing_date", dates.manufacturing_date || null);
            await dialog.set_value("batch_expiry_date", dates.expiry_date || null);
        }
        dialog = new frappe.ui.Dialog({
            title: __("Edit Informational Batch"),
            fields: [
                {
                    fieldname: "batch_no",
                    label: reference_only ? __("Informational Batch Reference") : __("Batch No"),
                    fieldtype: "Link", options: "Batch", default: row[fieldname],
                    description: reference_only
                        ? __("The Batch can belong to a different Item. This reference is excluded from stock posting.")
                        : "",
                    get_query: () => ({ filters }),
                    onchange: update_dates,
                },
                {
                    fieldname: "batch_manufacturing_date", label: __("Batch Manufacturing Date"),
                    fieldtype: "Date", read_only: 1, default: row.batch_manufacturing_date,
                },
                {
                    fieldname: "batch_expiry_date", label: __("Batch Expiry Date"),
                    fieldtype: "Date", read_only: 1, default: row.batch_expiry_date,
                },
            ],
            primary_action_label: __("Apply Batch"),
            async primary_action({ batch_no }) {
                if (frm.doc !== doc || !doc.items.includes(row) || allocations(frm)[row.name]) return;
                await frappe.model.set_value(row.doctype, row.name, fieldname, batch_no || null);
                dialog.hide();
            },
        });
        dialog.show();
    }

    function can_edit_informational_batch(frm, row) {
        const batch = frappe.meta.get_docfield(row.doctype, reference_field(frm, row), frm.docname);
        return frm.doc.docstatus === 1 && !frm.read_only && frm.perm[0]?.submit &&
            batch?.allow_on_submit && !batch.read_only && frm.perm[batch.permlevel || 0]?.write;
    }

    function row_references(frm, row) {
        return (frm.doc[reference_table] || []).filter((ref) => ref.item_row === row.name);
    }

    function delivery_references(frm, row) {
        const refs = row_references(frm, row);
        if (!row[stored_reference] || refs.some((ref) => ref.batch_no === row[stored_reference])) {
            return refs;
        }
        const saved = frm.doc.__onload?.devp_informational_batch_details?.[row.name] || [];
        const legacy = saved.find((ref) => ref.batch_no === row[stored_reference]);
        return [...refs, { ...legacy, batch_no: row[stored_reference], legacy: true }];
    }

    function can_edit_delivery_references(frm) {
        const field = frm.fields_dict[reference_table]?.df;
        if (!field || frm.read_only || frm.doc.docstatus === 2) return false;
        const perm = frm.perm[field.permlevel || 0];
        if (frm.is_new()) return Boolean(perm?.create);
        return Boolean(perm?.write && (
            frm.doc.docstatus === 0 || (field.allow_on_submit && frm.perm[0]?.submit)
        ));
    }

    async function edit_delivery_reference(frm, row, reference) {
        const doc = frm.doc;
        const item_code = row.item_code;
        const { message } = await frappe.db.get_value("Item", item_code, "has_batch_no");
        const filters = { disabled: 0 };
        if (Number(message?.has_batch_no)) filters.item = item_code;
        const can_apply = () => frm.doc === doc && doc.items.includes(row) &&
            row.item_code === item_code && can_edit_delivery_references(frm);
        if (!can_apply()) return;

        let selected_batch = reference?.batch_no || "";
        let pending = Promise.resolve();
        let dialog;
        function update_dates() {
            if (!dialog) return;
            const batch = dialog.get_value("batch_no") || "";
            if (batch === selected_batch) return;
            selected_batch = batch;
            const request = lookup_batch_dates(batch, "").then((dates) => {
                if (pending !== request) return;
                return Promise.all([
                    dialog.set_value("manufacturing_date", dates.manufacturing_date || null),
                    dialog.set_value("expiry_date", dates.expiry_date || null),
                ]);
            });
            pending = request;
            return request;
        }

        async function remove_reference() {
            if (reference.legacy) {
                await frappe.model.set_value(row.doctype, row.name, stored_reference, null);
            } else {
                frappe.model.clear_doc(reference.doctype, reference.name);
                // A Delivery Note can retain the legacy scalar alongside the
                // authoritative child row. Clear that scalar and its date
                // snapshot when removing the same reference so it cannot be
                // restored on reload.
                if (row[stored_reference] === reference.batch_no) {
                    await frappe.model.set_value(row.doctype, row.name, {
                        [stored_reference]: null,
                        batch_manufacturing_date: row.batch_manufacturing_date && !row.batch_no
                            ? null : row.batch_manufacturing_date,
                        batch_expiry_date: row.batch_expiry_date && !row.batch_no
                            ? null : row.batch_expiry_date,
                    });
                }
            }
        }

        function finish() {
            frm.dirty();
            frm.refresh_field(reference_table);
            frm.refresh_field("items");
            // refresh_field rebuilds the grid, so render the row after the
            // rebuild rather than updating a stale GridRow instance.
            render_batch_details(frm, frm.doc.items.find((item) => item.name === row.name) || row);
            dialog.hide();
        }

        dialog = new frappe.ui.Dialog({
            title: reference ? __("Edit Informational Batch") : __("Add Informational Batch"),
            fields: [
                {
                    fieldname: "batch_no", label: __("Batch Number"), fieldtype: "Link",
                    options: "Batch", reqd: 1, default: reference?.batch_no, get_query: () => ({ filters }),
                    description: __("This reference is excluded from stock posting."), onchange: update_dates,
                },
                {
                    fieldname: "manufacturing_date", label: __("Batch Manufacturing Date"),
                    fieldtype: "Date", default: reference?.manufacturing_date,
                },
                {
                    fieldname: "expiry_date", label: __("Batch Expiry Date"),
                    fieldtype: "Date", default: reference?.expiry_date,
                },
            ],
            primary_action_label: __("Apply Batch"),
            async primary_action() {
                const request = pending;
                await request;
                if (pending !== request || !can_apply()) return;
                const values = dialog.get_values();
                if (!values) return;
                if (delivery_references(frm, row).some((ref) =>
                    ref.batch_no === values.batch_no && ref.batch_no !== reference?.batch_no)) {
                    frappe.msgprint(__("This batch already has an informational reference on this item row."));
                    return;
                }
                const fields = {
                    ...values, item_row: row.name, item_row_number: row.idx,
                    manufacturing_date: values.manufacturing_date || null,
                    expiry_date: values.expiry_date || null,
                };
                const previous_batch = reference?.batch_no || "";
                if (reference && !reference.legacy) {
                    // Use the model API for existing child rows so the parent
                    // is dirty and the changed child values are included in
                    // the normal submitted-document update request.
                    await frappe.model.set_value(reference.doctype, reference.name, fields);
                } else {
                    if (reference) await remove_reference();
                    frm.add_child(reference_table, fields);
                }
                // Keep the legacy inline informational selector and snapshot
                // dates in sync with the reference being edited.  Never touch
                // the physical stock batch fields.
                const physical_batch = row.batch_no || row.serial_and_batch_bundle;
                if (!row[stored_reference] || row[stored_reference] === previous_batch) {
                    await frappe.model.set_value(row.doctype, row.name, stored_reference, values.batch_no);
                }
                if (!physical_batch) {
                    await frappe.model.set_value(row.doctype, row.name, {
                        batch_manufacturing_date: values.manufacturing_date || null,
                        batch_expiry_date: values.expiry_date || null,
                    });
                }
                finish();
            },
            ...(reference && {
                secondary_action_label: __("Remove Reference"),
                async secondary_action() {
                    if (!can_apply()) return;
                    await remove_reference();
                    finish();
                },
            }),
        });
        dialog.show();
    }

    function choose_delivery_reference(frm, row) {
        const references = delivery_references(frm, row);
        if (!references.length) return edit_delivery_reference(frm, row);
        const add = __("Add another batch");
        const choices = new Map(references.map((ref) => [__("Batch {0}", [ref.batch_no]), ref]));
        frappe.prompt({
            fieldname: "batch_reference", label: __("Informational Batch Reference"),
            fieldtype: "Select", options: [add, ...choices.keys()], reqd: 1,
        }, ({ batch_reference }) => edit_delivery_reference(frm, row, choices.get(batch_reference)),
        __("Edit Informational Batch"), __("Continue"));
    }

    function refresh_batch_button(frm) {
        const grid = frm.fields_dict.items.grid;
        const label = __("Edit Informational Batch");
        const is_delivery_note = frm.doctype === "Delivery Note";
        const eligible_rows = () => is_delivery_note ? [] : frm.doc.items.filter((row) =>
            informational_rows(frm).includes(row.name) && can_edit_informational_batch(frm, row));
        if (!eligible_rows().length) {
            grid.custom_buttons[label]?.addClass("hidden");
            return;
        }
        const edit = edit_informational_batch;
        grid.add_custom_button(label, () => {
            select_item(eligible_rows(), label, __("Select Row"), (row) => edit(frm, row));
        }, "top");
    }

    function hide_delivery_informational_field(frm) {
        if (frm.doctype !== "Delivery Note") return;
        const grid = frm.fields_dict.items?.grid;
        if (!grid) return;
        // This legacy field remains in the schema for historical data but is
        // never rendered as a physical stock allocation.
        grid.set_column_disp_in_list_view(stored_reference, false);
        grid.set_column_disp(stored_reference, false);
    }

    function configure_delivery_batch_columns(frm) {
        if (frm.doctype !== "Delivery Note") return;
        const grid = frm.fields_dict.items?.grid;
        if (!grid) return;
        // Keep the standard physical field available in the original grid,
        // expanded row and Configure Columns UI in every document mode.
        grid.update_docfield_property("batch_no", "hidden", 0);
        grid.update_docfield_property("batch_no", "in_list_view", 1);
        grid.update_docfield_property(stored_reference, "hidden", 1);
        grid.update_docfield_property(stored_reference, "in_list_view", 0);
        grid.refresh();
    }

    function get_display_batch_no(row, frm) {
        if (frm?.doc?.custom_informational_only) {
            return row?.custom_informational_batch_no || "";
        }
        return row?.batch_no || "";
    }

    function install_delivery_batch_grid_formatter() {
        const grid = cur_frm?.fields_dict?.items?.grid;
        const sample_row = grid?.grid_rows?.find((row) => row?.doc);
        const GridRow = frappe.ui.form?.GridRow;
        const prototype = GridRow?.prototype || (sample_row && Object.getPrototypeOf(sample_row));
        if (!prototype || prototype.__devp_batch_display_formatter) return;

        const original = prototype._format_static_value;
        if (typeof original !== "function") return;

        prototype._format_static_value = function (value, df, doc) {
            if (
                this.frm?.doctype === "Delivery Note" &&
                (df?.parent === "Delivery Note Item" || doc?.doctype === "Delivery Note Item") &&
                df?.fieldname === "batch_no"
            ) {
                const display_batch_no = Number(this.frm.doc.custom_informational_only) === 1
                    ? (doc?.custom_informational_batch_no || "")
                    : (doc?.batch_no || "");
                value = display_batch_no;
            }
            return original.call(this, value, df, doc);
        };
        prototype.__devp_batch_display_formatter = true;
    }

    function sync_delivery_batch_editor_display(frm, row) {
        if (!row || frm.doctype !== "Delivery Note" || !Number(frm.doc.custom_informational_only)) return;
        const grid_row = frm.fields_dict.items?.grid?.grid_rows_by_docname?.[row.name];
        const control = grid_row?.grid_form?.fields_dict?.batch_no;
        if (!control?.$input) return;
        const display_batch_no = Number(frm.doc.custom_informational_only) === 1
            ? (row.custom_informational_batch_no || "")
            : (row.batch_no || "");
        control.$input.val(display_batch_no);
    }

    function render_reference_details(details) {
        return details.map((batch) => {
            const fields = [
                [batch.fieldname === "batch_no" ? __("Batch No") : __("Informational Batch Reference"), batch.batch_no],
                [__("Batch Manufacturing Date"), date(batch.manufacturing_date)],
                [__("Batch Expiry Date"), date(batch.expiry_date)],
            ];
            return fields.map(([label, value]) => `<div><strong>${escape(label)}</strong> ${escape(value)}</div>`).join("");
        }).join('<hr class="my-2">');
    }

    function render_batch_details(frm, row) {
        const grid_row = frm.fields_dict?.items?.grid?.grid_rows_by_docname?.[row.name];
        const field = grid_row?.grid_form?.fields_dict.custom_posted_batches;
        if (!field) return;
        const allocation = allocations(frm)[row.name];
        const saved = frm.doc.__onload?.devp_informational_batch_details?.[row.name] || [];
        const posted = allocation?.show && allocation.batches?.length
            ? `<strong>${escape(__("Posted Batches"))}</strong><div>${posted_batch_summary(allocation, row)}</div>`
            : "";
        const additional = render_reference_details(row_references(frm, row));
        if (frm.doctype === "Delivery Note") {
            // Physical allocations and informational-only references share
            // this existing details cell without conflating their fields.
            field.html([posted, additional, render_reference_details(saved)].filter(Boolean).join("<hr class=\"my-2\">") );
            return;
        }
        if (allocation) {
            field.html([posted, render_reference_details(saved), additional].filter(Boolean).join('<hr class="my-2">'));
            return;
        }
        const eligible = informational_rows(frm).includes(row.name);
        if (!eligible && !row[stored_reference]) {
            field.html(additional);
            return;
        }
        const fieldname = reference_field(frm, row);
        const details = [{
            fieldname,
            batch_no: row[fieldname] || "",
            manufacturing_date: row[fieldname] ? row.batch_manufacturing_date : null,
            expiry_date: row[fieldname] ? row.batch_expiry_date : null,
        }, ...saved.filter((batch) => batch.fieldname !== fieldname && batch.batch_no !== row[fieldname])];
        field.html([render_reference_details(details), additional].filter(Boolean).join('<hr class="my-2">'));
        if (eligible && can_edit_informational_batch(frm, row)) {
            $('<button type="button" class="btn btn-default btn-xs mt-2">')
                .text(__("Edit Informational Batch"))
                .on("click", () => edit_informational_batch(frm, row))
                .appendTo(field.$wrapper);
        }
    }

    async function fetch_batch_dates(frm, cdt, cdn) {
        const row = locals[cdt][cdn];
        const allocation = allocations(frm)[cdn];
        // An informational-only stock item can have an empty allocation
        // marker. It must still fetch and persist dates from the informational
        // Batch; only a real physical allocation should short-circuit here.
        if (!row || (allocation && allocation.batches?.length)) return;

        const item = row.item_code;
        const fieldname = reference_field(frm, row);
        const batch = row[fieldname] || "";
        const bundle = row.serial_and_batch_bundle || "";
        const dates = await lookup_batch_dates(batch, bundle);

        if (locals[cdt][cdn] !== row || row.item_code !== item || (row[fieldname] || "") !== batch ||
            (row.serial_and_batch_bundle || "") !== bundle) return;

        await frappe.model.set_value(cdt, cdn, {
            batch_manufacturing_date: dates.manufacturing_date || null,
            batch_expiry_date: dates.expiry_date || null,
        });
        if (frm.doc.docstatus === 1) render_batch_details(frm, row);
    }

    function enable_submitted_item_fields(frm) {
        const grid = frm.fields_dict.items?.grid;
        if (!grid) return;

        const submitted = frm.doc.docstatus === 1;
        if (frm.doctype === "Sales Invoice") {
            // Enabling the parent table is necessary for GridRow to enter its
            // editable mode.  Row structure is still immutable after submit.
            // Apply this at runtime as well as through the Property Setter:
            // existing sites may still have stale DocType metadata until the
            // next migrate, while the bundled Desk script is already active.
            if (submitted && frm.perm[0]?.write) {
                grid.df.allow_on_submit = 1;
            }
            grid.cannot_add_rows = submitted;
            grid.cannot_delete_rows = submitted;
            grid.sortable_status = !submitted;
        }
        if (!submitted || frm.read_only || !frm.perm[0]?.write) return;

        // The parent Items table stays read-only after submit.  Frappe can
        // still make individual child fields writable when they explicitly
        // allow updates after submit.  Keep this list deliberately narrow so
        // stock, quantity, pricing, tax and accounting fields remain locked.
        for (const fieldname of [
            "description",
            "customer_description",
            "item_name",
            "custom_informational_batch_no",
            "batch_manufacturing_date",
            "batch_expiry_date",
        ]) {
            const field = frappe.meta.get_docfield(grid.doctype, fieldname, frm.docname);
            if (field?.allow_on_submit && !field.read_only) {
                grid.update_docfield_property(fieldname, "read_only", 0);
            }
        }
        grid.refresh();
    }

    const doctype = cur_frm.doctype;
    const child = doctype + " Item";
    frappe.ui.form.on(doctype, {
        setup(frm) {
            if (doctype === "Delivery Note") {
                frm.set_query(stored_reference, "items", informational_query);
                frm.set_query("batch_no", "items", physical_batch_query);
            }
            const original = frm.cscript.batch_no;
            if (original) {
                frm.cscript.batch_no = function (doc, cdt, cdn) {
                    // The draft handler also sets rates and changes serial/batch mode.
                    if (doc.docstatus === 0) return original.call(this, doc, cdt, cdn);
                };
            }
        },
        refresh(frm) {
            const grid = frm.fields_dict.items.grid;
            const label = __("Edit Submitted Item");
            const permission = frm.perm[0];
            const description = frappe.meta.get_docfield(grid.doctype, "description", frm.docname);
            if (
                frm.doctype === "Sales Invoice" && frm.doc.docstatus === 1 && permission?.write && permission.submit &&
                !frm.read_only && frm.doc.items.length && description?.allow_on_submit
            ) {
                grid.add_custom_button(label, () => open_submitted_item(grid), "top");
            } else {
                grid.custom_buttons[label]?.addClass("hidden");
            }
            enable_submitted_item_fields(frm);
            refresh_batch_button(frm);
            hide_delivery_informational_field(frm);
            configure_delivery_batch_columns(frm);
            install_delivery_batch_grid_formatter();
            frm.fields_dict.items?.grid?.refresh();
            install_physical_batch_save_interceptor(frm);
            if (frm.doctype === "Delivery Note") {
                // This query belongs to the informational Link. ERPNext's
                // standard batch_no query remains responsible for stock batches.
                frm.set_query(stored_reference, "items", informational_query);
                // Re-register after ERPNext refresh handlers so the selected
                // child row (not the parent document) supplies item_code and
                // warehouse to the standard batch query.
                frm.set_query("batch_no", "items", physical_batch_query);
            }
            if (frm.doc.docstatus !== 1) return;
            if (Object.values(allocations(frm)).some((allocation) => allocation.show)) {
                frm.add_custom_button(__("Posted Batch Correction"), () => show_batch_correction(frm));
            }
        },
        before_save(frm) {
            if (frm.__devp_batch_correction_in_flight) {
                frappe.throw(__("Physical Batch Correction is in progress. Please wait for the corrected document to open."));
            }
        },
        custom_informational_only(frm) {
            configure_delivery_batch_columns(frm);
        },
    });

    frappe.ui.form.on(child, {
        item_code(frm, cdt, cdn) {
            if (frm.doc.docstatus !== 0) return;
            if (frm.doctype === "Delivery Note") {
                refresh_batch_button(frm);
                render_batch_details(frm, locals[cdt][cdn]);
            }
            return frappe.model.set_value(cdt, cdn, {
                batch_manufacturing_date: null,
                batch_expiry_date: null,
            });
        },
        batch_no: correct_submitted_physical_batch,
        custom_informational_batch_no(frm, cdt, cdn) {
            const request = fetch_batch_dates(frm, cdt, cdn);
            if (frm.doctype === "Delivery Note") {
                return Promise.resolve(request).then(() => {
                    install_delivery_batch_grid_formatter();
                    frm.fields_dict.items?.grid?.refresh();
                    sync_delivery_batch_editor_display(frm, locals[cdt]?.[cdn]);
                });
            }
            return request;
        },
        serial_and_batch_bundle: fetch_batch_dates,
        items_remove(frm, cdt, cdn) {
            for (const ref of row_references(frm, { name: cdn })) {
                frappe.model.clear_doc(ref.doctype, ref.name);
            }
            if (frm.doctype === "Delivery Note") refresh_batch_button(frm);
        },
        form_render(frm, cdt, cdn) {
            const row = locals[cdt][cdn];
            render_batch_details(frm, row);
            sync_delivery_batch_editor_display(frm, row);
        },
    });
})();
