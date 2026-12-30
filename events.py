"""把照片依拍攝時間和座標分成事件，並保存使用者改過的事件名稱。"""
import collections
import json
import math
import os
import statistics
import threading
from datetime import datetime

GAP_HOURS = 6        # 隔超過這麼久就算另一個事件
TRIP_GAP_HOURS = 36  # 在外地時，隔夜不超過這麼久仍算同一趟
AWAY_KM = 30         # 離家超過這個距離算外地
MIN_PHOTOS = 5       # 少於這個張數不列為事件

_lock = threading.Lock()


def _km(a, b):
    p, q = math.radians(a[0]), math.radians(b[0])
    h = math.sin((q - p) / 2) ** 2 + math.cos(p) * math.cos(q) * math.sin(math.radians(b[1] - a[1]) / 2) ** 2
    return 12742 * math.asin(math.sqrt(h))


def _home(rows):
    """拍照天數最多的 0.1 度格當成家。"""
    days = collections.defaultdict(set)
    for r in rows:
        if r["pos"]:
            days[(round(r["pos"][0], 1), round(r["pos"][1], 1))].add(r["t"].date())
    return max(days, key=lambda c: len(days[c])) if days else None


def _away(rows, home):
    pts = [r["pos"] for r in rows if r["pos"]]
    if not pts or home is None:
        return None
    return _km((statistics.median(p[0] for p in pts), statistics.median(p[1] for p in pts)), home) > AWAY_KM


def group(rows):
    """rows 是同一年、依時間排好的照片。回傳（事件清單，零星照片數）。"""
    home, sessions = _home(rows), []
    for r in rows:
        if sessions and (r["t"] - sessions[-1][-1]["t"]).total_seconds() <= GAP_HOURS * 3600:
            sessions[-1].append(r)
        else:
            sessions.append([r])
    groups, i = [], 0
    while i < len(sessions):
        last = i
        if _away(sessions[i], home):
            k = i + 1
            # 沒有座標的段落，前後都在外地才併入
            while (k < len(sessions) and _away(sessions[k], home) is not False
                   and (sessions[k][0]["t"] - sessions[k - 1][-1]["t"]).total_seconds() <= TRIP_GAP_HOURS * 3600):
                if _away(sessions[k], home):
                    last = k
                k += 1
        groups.append([r for s in sessions[i:last + 1] for r in s])
        i = last + 1
    events = [g for g in groups if len(g) >= MIN_PHOTOS]
    return events, len(rows) - sum(map(len, events))


def _auto_name(rows):
    day = f'{rows[0]["t"].month}/{rows[0]["t"].day}'
    geo = [r for r in rows if r["region"]]
    if not geo:
        return day + "（沒有地點）"
    places = collections.Counter(p for r in geo for p in (r["place"] or "").split("、") if p).most_common(1)
    if places and places[0][1] >= .3 * len(geo):
        return places[0][0]
    cities = collections.Counter(r["city"] for r in geo if r["city"]).most_common(1)
    if cities and cities[0][1] >= .5 * len(geo):
        return f"{day} {cities[0][0]}"
    return day + " " + "、".join(x for x, _ in collections.Counter(r["region"] for r in geo).most_common(2))


def _names(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def load(con, names_path):
    """回傳 {年: (事件清單, 零星照片數)}，新的在前。每個事件的 ids 是照片 uuid，依時間排序。"""
    names, years = _names(names_path), collections.defaultdict(list)
    for uuid, taken, lat, lon, region, city, place in con.execute(
            "SELECT uuid, taken_at, latitude, longitude, region, city, place_name FROM photos "
            "WHERE is_video = 0 AND taken_at IS NOT NULL ORDER BY taken_at, uuid"):
        t = datetime.fromisoformat(taken[:19])
        years[t.year].append({"id": uuid, "t": t, "pos": None if lat is None or lon is None else (lat, lon),
                              "region": region, "city": city, "place": place})
    out = {}
    for year in sorted(years, reverse=True):
        groups, scattered = group(years[year])
        events = []
        for g in reversed(groups):
            ids = [r["id"] for r in g]
            # 名稱記在照片上，重新匯入或多了幾張照片後仍對得回來
            named = collections.Counter(names[x] for x in ids if x in names).most_common(1)
            events.append({"id": ids[0], "name": named[0][0] if named else _auto_name(g),
                           "start": str(g[0]["t"].date()), "end": str(g[-1]["t"].date()),
                           "count": len(g), "cover": ids[len(ids) // 2], "ids": ids})
        out[year] = (events, scattered)
    return out


def listing(years, year=None, q=None):
    """給 GET /api/events。有 q 就跨年份比對事件名稱，否則列出某一年。"""
    squash = lambda text: "".join(text.split()).lower()
    public = lambda events: [{k: v for k, v in e.items() if k != "ids"} for e in events]
    if q is not None:
        q = squash(q)
        return {"events": public(e for events, _ in years.values() for e in events if q and q in squash(e["name"]))}
    if not years:
        return {"years": [], "events": []}
    if year not in years:
        year = next(iter(years))
    events, scattered = years[year]
    return {"years": list(years), "year": year, "events": public(events), "scattered": scattered}


def find(years, event_id):
    return next((e for events, _ in years.values() for e in events if e["id"] == event_id), None)


def _save(names_path, names):
    tmp = str(names_path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(names, f, ensure_ascii=False, indent=0)
    os.replace(tmp, names_path)


def rename(names_path, ids, name):
    with _lock:
        names = _names(names_path)
        names.update(dict.fromkeys(ids, name))
        _save(names_path, names)


def inherit(names_path, sources):
    """重複的照片只留一張，留下的那張沒有名稱時，用其他張的。sources 是 {留下的 uuid: 同一張照片的所有 uuid}。"""
    names = _names(names_path)
    found = {keep: names[u] for keep, group in sources.items() if keep not in names for u in group if u in names}
    if found:
        _save(names_path, {**names, **found})
