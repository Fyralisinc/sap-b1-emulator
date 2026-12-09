"""Day-level finite capacity simulation for company production routes."""

import json
from collections import defaultdict
from datetime import date

from .state import _as_number, _date, _invalid, _quantity
from .valuation import receipt_value

SCHEMA = """
CREATE TABLE IF NOT EXISTS resource_capacity_settings (
    company TEXT PRIMARY KEY,
    resources TEXT NOT NULL,
    routes TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS order_capacity_routes (
    company TEXT NOT NULL,
    entry INTEGER NOT NULL,
    route TEXT NOT NULL,
    PRIMARY KEY (company, entry)
);
"""


def _ordinal(value):
    return date.fromisoformat(_date({"DocDate": value}, "")).toordinal()


def configure(store, db, company, profile):
    if not isinstance(profile, dict) or set(profile) != {"resources", "routes"}:
        raise _invalid("A capacity profile requires resources and routes objects.")
    resources, routes = profile["resources"], profile["routes"]
    if not isinstance(resources, dict) or not isinstance(routes, dict):
        raise _invalid("Resource and route definitions must be keyed objects.")
    calendars = {}
    for resource, schedule in resources.items():
        if not resource or not isinstance(schedule, dict) or set(schedule) - {"weekdays", "overrides"}:
            raise _invalid("A resource requires an identifier and a weekly capacity calendar.")
        weekly = schedule.get("weekdays")
        overrides = schedule.get("overrides", {})
        if not isinstance(weekly, list) or len(weekly) != 7 or not isinstance(overrides, dict):
            raise _invalid("List seven weekday capacities and optional ISO date overrides.")
        calendars[resource] = {
            "weekdays": [_quantity(hours, allow_zero=True) for hours in weekly],
            "overrides": {str(_ordinal(day)): _quantity(hours, allow_zero=True) for day, hours in overrides.items()},
        }
    normalized = {}
    for item, stages in routes.items():
        store._require_master(db, company, "Items", item)
        if not isinstance(stages, list) or not stages:
            raise _invalid("A route requires a list of stages in production order.")
        normalized[item] = []
        for stage in stages:
            if not isinstance(stage, dict) or set(stage) != {"resource", "setupHours", "hoursPerUnit"}:
                raise _invalid("Each route stage needs resource, setupHours, and hoursPerUnit.")
            resource = stage["resource"]
            if not isinstance(resource, str) or resource not in calendars:
                raise _invalid("Every route stage must use a configured resource.")
            setup = _quantity(stage["setupHours"], allow_zero=True)
            per_unit = _quantity(stage["hoursPerUnit"], allow_zero=True)
            if not (setup or per_unit):
                raise _invalid("Route stages require positive setup time or unit time.")
            normalized[item].append({"resource": resource, "setup": setup, "per_unit": per_unit})
    for row in db.execute("SELECT route FROM order_capacity_routes WHERE company = ?", (company,)):
        if any(stage["resource"] not in calendars for stage in json.loads(row["route"])):
            raise _invalid("Keep resources referenced by existing production routes.")
    db.execute("""INSERT INTO resource_capacity_settings VALUES (?, ?, ?)
                  ON CONFLICT (company) DO UPDATE SET resources=excluded.resources, routes=excluded.routes""",
               (company, json.dumps(calendars), json.dumps(normalized)))


def capture_order(db, company, entry):
    row = db.execute("""SELECT o.item_code, o.order_type, s.routes
                        FROM production_orders o JOIN resource_capacity_settings s USING (company)
                        WHERE o.company = ? AND o.entry = ?""", (company, entry)).fetchone()
    if row is not None and row["order_type"] != "bopotDisassembly":
        route = json.loads(row["routes"]).get(row["item_code"])
        if route:
            db.execute("INSERT INTO order_capacity_routes VALUES (?, ?, ?)", (company, entry, json.dumps(route)))


def _capacity(calendars, resource, day):
    calendar = calendars[resource]
    return calendar["overrides"].get(str(day), calendar["weekdays"][(day - 1) % 7])


def _schedule(calendars, used, order, start, end, direction):
    route = json.loads(order["route"])
    quantity = order["planned_quantity"] - order["completed_quantity"] - order["rejected_quantity"]
    stage_hours = [stage["setup"] + receipt_value(stage["per_unit"], quantity) for stage in route]
    indices = range(len(route)) if direction == "forward" else range(len(route) - 1, -1, -1)
    step = 1 if direction == "forward" else -1
    day = start if step == 1 else end
    tentative = defaultdict(int)
    stages = []
    for index in indices:
        resource = route[index]["resource"]
        remaining = stage_hours[index]
        allocations = []
        while remaining and start <= day <= end:
            key = resource, day
            free = _capacity(calendars, *key) - used[key] - tentative[key]
            assigned = min(remaining, free)
            if assigned:
                tentative[key] += assigned
                allocations.append({"Date": date.fromordinal(day).isoformat(), "Hours": _as_number(assigned)})
                remaining -= assigned
            day += step
        if remaining:
            return {"Status": "shortfall", "Stage": index + 1, "Resource": resource,
                    "UnallocatedHours": _as_number(remaining)}
        stages.append({"Stage": index + 1, "Resource": resource, "Hours": _as_number(stage_hours[index]),
                       "Allocations": sorted(allocations, key=lambda allocation: allocation["Date"])})
    for key, hours in tentative.items():
        used[key] += hours
    return {"Status": "scheduled", "Stages": sorted(stages, key=lambda stage: stage["Stage"])}


def plan(db, company, from_date, through_date, direction):
    first, last = _ordinal(from_date), _ordinal(through_date)
    if first > last or last - first >= 366:
        raise _invalid("Choose an ordered capacity window of at most 366 days.")
    if direction not in ("forward", "backward"):
        raise _invalid("Choose forward or backward resource scheduling.")
    settings = db.execute("SELECT resources FROM resource_capacity_settings WHERE company = ?", (company,)).fetchone()
    calendars = json.loads(settings["resources"]) if settings else {}
    orders = db.execute("""SELECT o.*, c.route, COALESCE(o.start_date, MIN(o.posting_date, o.due_date)) AS capacity_start
                          FROM production_orders o JOIN order_capacity_routes c USING (company, entry)
                          WHERE o.company = ? AND o.status IN ('boposPlanned', 'boposReleased')
                            AND COALESCE(o.start_date, MIN(o.posting_date, o.due_date)) <= ? AND o.due_date >= ?
                            AND o.planned_quantity > o.completed_quantity + o.rejected_quantity
                          ORDER BY o.due_date, o.entry""", (company, through_date, from_date))
    used = defaultdict(int)
    results = []
    for order in orders:
        earliest = max(first, _ordinal(order["capacity_start"]))
        latest = min(last, _ordinal(order["due_date"]))
        results.append({"ProductionOrder": order["entry"], "ItemCode": order["item_code"],
                        **_schedule(calendars, used, order, earliest, latest, direction)})
    loads = [{"Resource": resource, "Date": date.fromordinal(day).isoformat(), "Hours": _as_number(hours),
              "Capacity": _as_number(_capacity(calendars, resource, day))}
             for (resource, day), hours in sorted(used.items(), key=lambda item: (item[0][1], item[0][0])) if hours]
    return {"FromDate": from_date, "ThroughDate": through_date, "Direction": direction,
            "Orders": results, "ResourceLoads": loads}
