"""Cross-provider model families for like-for-like transformation pricing.

A family is a capability tier, not a bare provider name: mini/nano/pro tiers stay
separate because moving work between them is real routing, while versioned members
of one tier (gpt-5-codex -> gpt-5.4, gemini-2.5-pro -> gemini-3-pro) are generation
movement and must use one current reference card.
"""
import re

_GPT_RE = re.compile(r"^gpt-(\d+)(o)?(?:\.(\d+))?(?:-(.+))?$")
_GEMINI_VERSION_RE = re.compile(r"^gemini-(?:omni-)?(\d+)(?:\.(\d+))?")
_MODIFIER_RE = re.compile(r"-(?:preview|latest)(?:-customtools)?$")


_EFFORT_RE = re.compile(r"-(?:minimal|low|medium|high|xhigh|(?<!-codex-)max)$")


def without_effort(model):
    """The id without a reasoning-effort ending ("gemini-4-neon-high"), or None when it has none.

    For ids that have no card of their own: some real names end like an effort
    ("gpt-5.1-codex-max"), so look the exact name up first. A "-codex-max" without
    a card is a model we do not know, never the cheaper codex one."""
    base = _EFFORT_RE.sub("", model)
    return base if base != model else None


def _version(major, minor):
    return (int(major), int(minor or 0))


def openai_family(model):
    """(stable group key, version) for a priced OpenAI id, or None."""
    if not isinstance(model, str):
        return None
    value = model.lower()
    m = _GPT_RE.fullmatch(value)
    if not m:
        o_series = re.fullmatch(r"o(\d+)(?:-(mini|pro))?", value)
        if o_series:
            # o1 -> o3 is a generation move inside one reasoning tier.
            return (f"openai:o-{o_series.group(2) or 'standard'}", _version(o_series.group(1), 0))
        return None
    suffix = (m.group(4) or "").lower()
    if m.group(2):
        suffix = "omni" + (("-" + suffix) if suffix else "")
    base = _MODIFIER_RE.sub("", suffix)
    base = base.removesuffix("-customtools")
    if base.startswith("turbo") and m.group(1) == "3":
        # gpt-3.5-turbo is a far cheaper tier than the gpt-4 flagships.
        tier = "3.5-turbo"
    elif base in ("", "codex", "codex-max", "chat", "sol", "omni", "turbo", "1106"):
        # Flagship generations: gpt-4 / 4-turbo / 4o / 4.1 / 5.x / codex(-max).
        tier = "standard"
    elif base.endswith("mini"):
        tier = "mini"
    elif base.endswith("nano"):
        tier = "nano"
    elif base.endswith("pro"):
        tier = "pro"
    elif base.startswith("cyber"):
        tier = "cyber"
    elif base.startswith("terra"):
        tier = "terra"
    elif base.startswith("luna"):
        tier = "luna"
    elif base.startswith("astra-law"):
        tier = "astra-law"
    elif base.startswith("astra"):
        tier = "astra"
    elif base.startswith("rosalind"):
        tier = "rosalind"
    elif base.startswith("omni"):
        tier = base
    else:
        tier = base or "standard"
    return (f"openai:gpt-{tier}", _version(m.group(1), m.group(3)))


def gemini_family(model):
    """(stable group key, version) for a priced Gemini id, or None."""
    if not isinstance(model, str):
        return None
    value = model.lower()
    if not value.startswith("gemini-"):
        return None
    vm = _GEMINI_VERSION_RE.match(value)
    version = _version(vm.group(1), vm.group(2)) if vm else (0, 0)
    if value.startswith("gemini-omni-"):
        # The multimodal omni tier is priced about 2x standard flash.
        tier = "omni-flash" if "flash" in value else "omni"
    elif "flash-lite" in value:
        tier = "flash-lite"
    elif "flash" in value:
        tier = "flash"
    elif "pro" in value:
        tier = "pro"
    elif value.startswith("gemini-gemma"):
        tier = value[len("gemini-"):].split("-it")[0].rstrip("-")
    elif value.startswith("gemini-robotics"):
        tier = "robotics"
    elif vm:
        rest = value[vm.end():].strip("-")
        tier = rest.split("-", 1)[0] if rest else "standard"
    else:
        tier = value[len("gemini-"):].replace("-latest", "") or "standard"
    return (f"gemini:{tier}", version)


def foreign_group_key(facade, model):
    """Stable like-for-like group for a priced OpenAI/Gemini id, or None."""
    for normalizer, classifier in (
            ("_normalize_openai_model_name", openai_family),
            ("_normalize_gemini_model_name", gemini_family)):
        try:
            exact = getattr(facade, normalizer)(model)
        except Exception:
            exact = None
        if exact:
            family = classifier(exact)
            if family:
                return family[0]
    return None


def newest_reference(group, openai_table=None, gemini_table=None):
    """Newest exact model id in a stable group, or None when the group is foreign
    to the supplied rate tables. Versionless aliases lose to versioned cards."""
    if not isinstance(group, str):
        return None
    if group.startswith("openai:"):
        table, classifier = openai_table or {}, openai_family
    elif group.startswith("gemini:"):
        table, classifier = gemini_table or {}, gemini_family
    else:
        return None
    best = None
    for key in table:
        family = classifier(key)
        if not family or family[0] != group:
            continue
        preview_penalty = 0 if ("preview" not in key and "latest" not in key) else -1
        score = (family[1][0], family[1][1], preview_penalty, -len(key))
        if best is None or score > best[0]:
            best = (score, key)
    return best[1] if best else None
