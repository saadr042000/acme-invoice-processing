"""Example reference data for a new inventory database.

Items and stock come from the brief. Everything else is ours: prices and vendors are inferred from
the sample invoices, and the exchange rates are fixed examples, not market rates.
"""

# item, stock, USD price, category
ITEMS = (
    ("WidgetA", 15, "250.00", "Widgets"),
    ("WidgetB", 10, "500.00", "Widgets"),
    ("GadgetX", 5, "750.00", "Gadgets"),
    ("FakeItem", 0, None, None),
)

_WIDGETS, _BOTH = ("Widgets",), ("Widgets", "Gadgets")

# name, status, currency, payment terms (None if they vary or are not known), item categories.
# QuickShip Distributers and NoProd Industries are left out on purpose: nobody has approved them.
VENDORS = (
    ("Widgets Inc.", "ACTIVE", "USD", None, _WIDGETS),
    ("Gadgets Co.", "ACTIVE", "USD", "Net 30", ("Gadgets",)),
    ("Precision Parts Ltd.", "ACTIVE", "USD", "Net 30", _BOTH),
    ("Global Supply Chain Partners", "ACTIVE", "USD", "Net 60", _BOTH),
    ("Acme Industrial Supplies", "ACTIVE", "USD", "Net 15", _WIDGETS),
    ("MegaWidgets Corp", "ACTIVE", "USD", None, _BOTH),
    ("Consolidated Materials Group", "ACTIVE", "USD", "Net 30", _BOTH),
    ("Summit Manufacturing Co.", "ACTIVE", "USD", "Net 30", _WIDGETS),
    ("FastShip Ltd.", "ACTIVE", "USD", "Net 30", _BOTH),
    ("Atlas Industrial Supply", "ACTIVE", "USD", "Net 60", _BOTH),
    ("TechParts International", "ACTIVE", "EUR", "Net 30", _WIDGETS),
    ("Reliable Components Inc.", "ACTIVE", "USD", None, _BOTH),
    ("Fraudster LLC", "BLOCKED", "USD", None, ()),
)

# vendor, item, agreed price, currency
VENDOR_PRICES = (
    ("TechParts International", "WidgetA", "225.00", "EUR"),
    ("TechParts International", "WidgetB", "475.00", "EUR"),
)

# currency, value of one unit in USD, date of the rate
EXCHANGE_RATES = (("EUR", "1.10", "2026-01-01"), ("GBP", "1.30", "2026-01-01"))
