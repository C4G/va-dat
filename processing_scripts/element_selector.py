"""Generate short, readable, and unambiguous CSS selectors."""

from soupsieve import escape


def _document(element):
    current = element
    while current.parent is not None:
        current = current.parent
    return current


def _semantic_token(element) -> str:
    element_id = element.get("id")
    if element_id:
        return f"#{escape(str(element_id))}"

    token = element.name
    classes = element.get("class") or []
    if isinstance(classes, str):
        classes = classes.split()
    if classes:
        shortest_class = min((str(class_name) for class_name in classes), key=len)
        token += f".{escape(shortest_class)}"
    return token


def _element_candidates(element) -> list[str]:
    """Return readable selectors for one element, shortest first."""
    candidates = []
    element_id = element.get("id")
    if element_id:
        candidates.append(f"#{escape(str(element_id))}")
    classes = element.get("class") or []
    if isinstance(classes, str):
        classes = classes.split()
    candidates.extend(f"{element.name}.{escape(str(name))}" for name in classes)
    if len(classes) > 1:
        candidates.append(
            element.name + "".join(f".{escape(str(name))}" for name in classes)
        )
    candidates.append(element.name)
    return sorted(dict.fromkeys(candidates), key=len)


def _indexed_token(element) -> str:
    token = _semantic_token(element)
    if element.get("id") or not element.parent:
        return token
    siblings = element.parent.find_all(element.name, recursive=False)
    if len(siblings) > 1:
        token += f":nth-of-type({siblings.index(element) + 1})"
    return token


def _selects_only(document, selector: str, element) -> bool:
    matches = document.select(selector)
    return len(matches) == 1 and matches[0] == element


def semantic_selector(element) -> str:
    """Return the shortest practical CSS selector unique in the document.

    IDs and class names are preferred because they are readable and relatively
    resilient to unrelated DOM changes. Ancestors are added only as needed;
    positional selectors are the final fallback.
    """
    if element is None or not getattr(element, "name", None):
        return ""

    document = _document(element)
    ancestors = []
    current = element
    while current and current.name and current.name != "[document]":
        ancestors.append(current)
        current = current.parent

    for selector in _element_candidates(element):
        if _selects_only(document, selector, element):
            return selector

    # First try semantic suffixes, from the element alone outward.
    tokens = [_semantic_token(item) for item in ancestors]
    for depth in range(1, len(tokens) + 1):
        selector = " > ".join(reversed(tokens[:depth]))
        if _selects_only(document, selector, element):
            return selector

    # Add sibling positions only when the semantic chain is insufficient.
    indexed_tokens = [_indexed_token(item) for item in ancestors]
    for depth in range(1, len(indexed_tokens) + 1):
        selector = " > ".join(reversed(indexed_tokens[:depth]))
        if _selects_only(document, selector, element):
            return selector

    # A complete indexed path should always be unique for a parsed document.
    return " > ".join(reversed(indexed_tokens))
