"""Creator pages for the whole archive, from the people the site's index already stores (no model calls).

Design: docs/superpowers/specs/2027-01-02-creators-backfill-design.md
"""
import pawed_people as pp


def _names(p):
    return {k for k in (pp.pawed_index._key(p.get("en")), pp.pawed_index._key(p.get("he"))) if k}


def compare(store, articles):
    """How the index's on-air people (host / guest) match the pilot's (creator / guest), over the episodes both read."""
    index = {a.get("vid"): a["ent"] for a in articles if isinstance(a.get("ent"), dict) and a["ent"].get("llm")}
    episodes = pilot_on = found = index_on = wrong = 0
    for vid, e in (store.get("episodes") or {}).items():
        if vid not in index:
            continue
        episodes += 1
        want = [_names(m) for m in e.get("mentions") or [] if m.get("sure") and m.get("role") in ("creator", "guest")]
        got = [_names(p) for p in index[vid].get("people") or [] if isinstance(p, dict) and p.get("role") in ("host", "guest")]
        pilot_on, index_on = pilot_on + len(want), index_on + len(got)
        found += sum(1 for w in want if any(w & g for g in got))
        wrong += sum(1 for g in got if not any(g & w for w in want))
    return {"episodes": episodes, "pilot_on_air": pilot_on, "found_pct": round(100 * found / pilot_on) if pilot_on else 0,
            "index_on_air": index_on, "wrong_pct": round(100 * wrong / index_on) if index_on else 0}
