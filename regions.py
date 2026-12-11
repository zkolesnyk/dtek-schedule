"""Графіки решти областей через бібліотеку ua_outages (github.com/fastiuk/ukraine-energy-monitor, MIT).

out/regions/<оператор>.json = {id, name, region, regionName, groups, ok, error, source, at,
days: {"YYYY-MM-DD": {"updated": iso|null, "groups": {"1.1": [[з, до, можливе], ...]}}}} — хвилини доби за Києвом.
out/regions/index.json — усі області й оператори зі станом. Захист сайтів не обходимо: що не відповідає — ok=false.
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime

from ua_outages import OPERATORS, REGIONS, Fetcher, NotApplied, now_kyiv
from ua_outages.http import new_session
from ua_outages.models import KYIV
from ua_outages.providers.base import AddressSource

OUT = "out/regions"


def minutes(day, moment) -> int:
    start = datetime.combine(day, datetime.min.time(), KYIV)
    return max(0, min(1440, round((moment.astimezone(UTC) - start.astimezone(UTC)).total_seconds() / 60)))


async def one(op, session) -> dict:
    base = {
        "id": op.id, "name": op.name, "region": op.region, "groups": list(op.groups),
        "groupLabel": op.group_label, "note": op.note, "site": op.site,
        "at": datetime.now(UTC).isoformat(), "ok": False, "error": None, "source": None, "days": {},
    }
    sources = [s for s in op.sources if not isinstance(s, AddressSource)]
    if not sources:
        base["error"] = "немає джерела без адреси" if op.sources else (op.note or "немає джерела")
        return base
    errors = []
    for source in sources:
        try:
            schedules = await asyncio.wait_for(source.fetch(Fetcher(session, source.hosts), now_kyiv()), 90)
        except NotApplied:
            return {**base, "ok": True, "source": source.name, "error": "графіки зараз не застосовуються"}
        except Exception as err:  # noqa: BLE001 — пробуємо наступне джерело
            errors.append(f"{source.name}: {type(err).__name__}: {str(err)[:200]}")
            continue
        days = {}
        for day, sch in sorted(schedules.items()):
            groups = {}
            for group, outages in sch.groups.items():
                groups[group] = [[minutes(day, o.start), minutes(day, o.end), bool(o.possible)] for o in outages]
            days[day.isoformat()] = {
                "updated": sch.updated_at.isoformat() if sch.updated_at else None,
                "groups": groups,
                "unknown": list(sch.unknown.keys()),
            }
        return {**base, "ok": True, "source": source.name, "days": days}
    base["error"] = " | ".join(errors)
    return base


async def main() -> None:
    os.makedirs(OUT, exist_ok=True)
    async with new_session() as session:
        results = await asyncio.gather(*(one(op, session) for op in OPERATORS))
    for r in results:
        with open(f"{OUT}/{r['id']}.json", "w", encoding="utf-8") as f:
            json.dump(r, f, ensure_ascii=False, separators=(",", ":"))
        print(f"{r['id']:18} ok={r['ok']} days={list(r['days'])} {r['error'] or ''}"[:300])
    index = {
        "at": datetime.now(UTC).isoformat(),
        "regions": [{"id": g.id, "name": g.name, "occupied": g.occupied, "operators": list(g.operators)} for g in REGIONS],
        "operators": {r["id"]: {k: r[k] for k in ("name", "region", "ok", "error", "source", "groupLabel")} | {"days": list(r["days"])} for r in results},
    }
    with open(f"{OUT}/index.json", "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    asyncio.run(main())
