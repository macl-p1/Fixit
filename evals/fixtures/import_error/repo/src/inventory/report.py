from inventory.stock import item_count


def summary(items: list[str]) -> str:
    return f"{item_count(items)} items"
