"""Read-only lookups offered to the investigator."""

from acme_invoices.ports import Inventory, Ledger, Tool


def investigation_tools(inventory: Inventory, ledger: Ledger) -> tuple[Tool, ...]:
    def lookup_item(name: str) -> object:
        item = inventory.find(name)
        return {"found": False} if item is None else {"found": True, **item.model_dump()}

    return (
        Tool(
            "lookup_item", "Get the stock and USD catalogue price of an item.", "name", lookup_item
        ),
        Tool(
            "find_similar_items",
            "Find inventory names that resemble a name. A resemblance is not a match.",
            "name",
            inventory.similar,
        ),
        Tool(
            "get_vendor_history",
            "Count a vendor's earlier invoices by result. Also works for a former name.",
            "vendor",
            lambda vendor: ledger.vendor_history(vendor).model_dump(),
        ),
    )
