"""Conservative cross-target evidence checks; semantic review remains mandatory."""

import re


_FAMILIES = {
    "anthropic": ("claude",),
    "openai": ("codex", "gpt-"),
    "google": ("gemini",),
}
_PRODUCT_MARKERS = re.compile(
    r"(?<![a-z0-9])(?:claude|anthropic|codex|openai|gpt(?:-[a-z0-9.]+)?|gemini|"
    r"api|sdk|cli|endpoint|configuration|config|settings?|flags?)(?![a-z0-9])"
    r"|クロード|コーデックス|ジェミニ",
    re.IGNORECASE,
)
_GENERAL_AGENT = re.compile(r"\bagents?\b", re.IGNORECASE)


def permits(source, target, targets, excerpt, scope, recommendation, recommendation_ja=""):
    if not isinstance(source, dict) or not isinstance(targets, dict) \
            or not isinstance(target, str) \
            or target not in targets or not isinstance(targets[target], dict) \
            or targets[target].get("id") != target \
            or not isinstance(recommendation_ja, str) \
            or not all(isinstance(value, str) and value.strip()
                       for value in (excerpt, scope, recommendation)):
        return False
    if target == "common":
        return bool(_GENERAL_AGENT.search(excerpt) and _GENERAL_AGENT.search(scope)) \
            and not _PRODUCT_MARKERS.search(" ".join((excerpt, scope, recommendation, recommendation_ja)))
    name = targets[target].get("name")
    if not isinstance(name, str) or not name.strip():
        return False
    marker = name.casefold()
    if marker not in excerpt.casefold() or marker not in scope.casefold():
        return False
    if source.get("target") == target:
        return True
    publisher = str(source.get("publisher", "")).casefold()
    family = _FAMILIES.get(publisher)
    if not family or not any(target == prefix or target.startswith(prefix + "-")
                             or prefix.endswith("-") and target.startswith(prefix)
                             for prefix in family):
        return False
    return True
