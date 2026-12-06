

def find_by_name[T](list: list[T], name: str) -> T | None:
    """Find an element in the list with matching name."""
    for item in list:
        if hasattr(item, "name") and getattr(item, "name") == name:
            return item
    return None
