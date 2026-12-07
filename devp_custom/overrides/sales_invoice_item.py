def calculate_amount(doc, method=None):
    """Keep ``manual_amount`` informational and independent.

    ERPNext's transaction controller is the sole owner of ``amount`` and all
    dependent totals.  In particular, a manual amount must never alter the
    posted selling rate or replace the calculated line amount.
    """
    return
