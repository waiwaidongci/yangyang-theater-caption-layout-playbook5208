"""Use structured domain evidence and preserve exact quoted provenance."""
from . import releases


def common_record(raw, required):
    releases.fields(raw, ("heading", "quotation", *required))
    return {"heading": releases.text(raw["heading"], 150), "quotation": releases.text(raw["quotation"], 1800)}


def common_query(raw, required):
    releases.fields(raw, ("words", *required))
    value = raw["words"]
    if not isinstance(value, str) or len(value) > 160:
        raise ValueError("words must be a string up to 160 characters")
    return {"words": releases.text(value, 160) if value.strip() else ""}


def choice(raw, choices):
    if raw not in choices:
        raise ValueError("Unknown value. Expected one of " + ", ".join(choices))
    return raw


def keys(raw, parser=releases.key, minimum=1, maximum=20):
    if not isinstance(raw, list) or not minimum <= len(raw) <= maximum:
        raise ValueError(f"Use between {minimum} and {maximum} list entries")
    normalized = [parser(item) for item in raw]
    if len(set(normalized)) != len(normalized):
        raise ValueError("Duplicate list entry")
    return sorted(normalized)


def interval(raw, low=0, high=3600):
    if not isinstance(raw, list) or len(raw) != 2:
        raise ValueError("Use a two-endpoint interval")
    left = releases.integer(raw[0], low, high - 1)
    return [left, releases.integer(raw[1], left + 1, high)]


def result(status, issuable, **details):
    return {"state": status, "issuable": issuable} | details


def unverified():
    return result("evidence_unavailable", False), []


def compile_answer(query, ranked, reader, channel, hidden, clock):
    decision, citations = decide(query, ranked, reader, channel, hidden, clock)
    eligible = {row["document"]: row for _, row in ranked}
    distinct = {row["document"]: row for row in citations}
    if any(eligible.get(name) != row for name, row in distinct.items()):
        raise RuntimeError("Citation must come from the visible evidence set")
    if len(distinct) > 64:
        return result("refinement_required", False), []
    if decision["issuable"] and not distinct:
        raise RuntimeError("An issuable decision requires at least one citation")
    return decision, list(distinct.values())

CONTROLS = ("touch", "remote", "wheel")
STAGES = ("changing-language", "restoring-captions")
CHANNELS = ("audience-help", "usher-desk")
PARTS = {"changing-language": ("open", "select", "confirm"),
         "restoring-captions": ("open", "enable", "confirm")}


def validate(raw):
    base = common_record(raw, ("venue", "screen", "control", "stage", "locale", "phase", "step",
                               "instruction", "track"))
    stage = choice(raw["stage"], STAGES)
    return base | {"venue": releases.key(raw["venue"]), "screen": releases.key(raw["screen"]),
                   "control": choice(raw["control"], CONTROLS + ("generic",)), "stage": stage,
                   "locale": releases.key(raw["locale"]).lower(), "phase": interval(raw["phase"], 0, 200),
                   "step": choice(raw["step"], PARTS[stage]), "instruction": releases.text(raw["instruction"], 350),
                   "track": releases.key(raw["track"])}


def query(raw):
    base = common_query(raw, ("venue", "screen", "control", "stage", "locale", "languages", "firmware"))
    locale = releases.key(raw["locale"]).lower()
    alternatives = keys(raw["languages"], lambda item: releases.key(item).lower(), 0, 4)
    if locale in alternatives:
        raise ValueError("The main locale cannot be one of its alternatives")
    return base | {"venue": releases.key(raw["venue"]), "screen": releases.key(raw["screen"]),
                   "control": choice(raw["control"], CONTROLS), "stage": choice(raw["stage"], STAGES),
                   "locale": locale, "languages": alternatives, "firmware": releases.integer(raw["firmware"], 0, 199)}


def search_fields(record):
    return [(record["venue"], 4), (record["screen"], 6), (record["control"], 3), (record["locale"], 2),
            (record["instruction"], 4), (record["track"], 2), (record["step"], 1)]


def relevance(question, row, clock):
    if any(question[key] != row[key] for key in ("screen", "venue", "stage")):
        return None
    if row["control"] not in (question["control"], "generic"):
        return None
    if not row["phase"][0] <= question["firmware"] < row["phase"][1]:
        return None
    if row["locale"] not in [question["locale"], *question["languages"]]:
        return None
    return (1000 if row["control"] == question["control"] else 0) + 200 - (row["phase"][1] - row["phase"][0])


def _guide(question, pool, track, locale):
    steps, refs, missing, conflicts = [], [], [], []
    for step in PARTS[question["stage"]]:
        candidates = [(score, row) for score, row in pool if row["payload"]["step"] == step]
        if not candidates:
            missing.append(step)
            continue
        weight = max(score for score, _ in candidates)
        selected = [row for score, row in candidates if score == weight]
        refs.extend(selected)
        phrases = {row["payload"]["instruction"] for row in selected}
        if len(phrases) != 1:
            conflicts.append(step)
        else:
            steps.append({"step": step, "instruction": next(iter(phrases))})
    return {"missing": missing, "conflicts": conflicts, "instructions": steps, "track": track, "locale": locale}, refs


def decide(question, ranked, reader, channel, hidden, clock):
    if channel not in CHANNELS or hidden or not ranked:
        return unverified()
    pools = {}
    for weight, row in ranked:
        payload = row["payload"]
        pools.setdefault((payload["locale"], payload["track"]), []).append((weight, row))
    complete, partial = [], []
    for (locale, track), pool in sorted(pools.items()):
        outcome, cited = _guide(question, pool, track, locale)
        strength = sum(max((weight for weight, row in pool if row["payload"]["step"] == step), default=0)
                       for step in PARTS[question["stage"]])
        precedence = (locale != question["locale"], -strength)
        ordering = (*precedence, locale, track)
        if outcome["conflicts"] or outcome["missing"]:
            partial.append((ordering, outcome, cited))
        else:
            complete.append((ordering, outcome, cited))
    if complete:
        ordering, chosen, cited = min(complete, key=lambda value: value[0])
        if partial:
            scope, warning, warning_citations = min(partial, key=lambda value: value[0])
            if warning["conflicts"] and scope[:2] <= ordering[:2]:
                return result("layout_steps_conflict", False, locale=warning["locale"], conflicts=warning["conflicts"]), warning_citations
        return result("self_service_path", True, locale=chosen["locale"], track=chosen["track"],
                      fallback=chosen["locale"] != question["locale"], instructions=chosen["instructions"]), cited
    _, chosen, cited = min(partial, key=lambda value: value[0])
    if chosen["conflicts"]:
        return result("layout_steps_conflict", False, locale=chosen["locale"], conflicts=chosen["conflicts"]), cited
    return result("layout_guide_incomplete", False, locale=chosen["locale"], missing=chosen["missing"]), cited


def narrow(scored):
    return scored
