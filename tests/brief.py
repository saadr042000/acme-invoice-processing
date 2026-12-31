"""The brief's own table of what should happen to its sample invoices."""

# The finding that each problem invoice must have. None means that it passes validation cleanly.
BRIEF_TABLE = {
    "invoice_1001.txt": None,
    "invoice_1004.json": None,
    "invoice_1006.csv": None,
    "invoice_1002.txt": "OVER_STOCK",
    "invoice_1003.txt": "OUT_OF_STOCK",
    "invoice_1008.txt": "UNKNOWN_ITEM",
    "invoice_1016.json": "UNKNOWN_ITEM",
    "invoice_1009.json": "INVALID_QUANTITY",
}


def matches_brief(name: str, codes: list[str]) -> bool:
    """Whether the findings of all agents and rules agree with the brief's table."""
    if name not in BRIEF_TABLE:
        return True
    required = BRIEF_TABLE[name]
    return required in codes if required else not codes
