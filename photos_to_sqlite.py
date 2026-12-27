"""把資料夾裡的照片時間和 GPS 匯出成 photos.db。對照片只讀不寫。

用法：python photos_to_sqlite.py <照片資料夾> [更多資料夾 ...] [--exclude 資料夾名稱 ...] [-o photos.db]
--exclude 會略過任何一層叫這個名稱的資料夾，例如 --exclude 截圖 存圖
每次執行都會重建整個資料庫，所以要把想查的資料夾一次列齊。做完才換上新的，舊的留成 photos.prev.db。
網頁上的「選擇照片資料夾」也是執行這支程式。
需要：pillow、pillow-heif、pyshp、shapely
地名用 town_boundary/town.zip（內政部鄉鎮市區界線）在本機換算，座標不會傳出去。
只涵蓋台灣，國外照片的地名留空。
景點名稱用 landmarks.csv（中心座標和半徑公里），可自行增修，一張照片可屬於多個景點。
另外用 attractions.csv（觀光署的全台景點，由 make_attractions.py 產生）補充：每張照片只算最近的一個，
要在 250 公尺內，而且同一個景點拍 3 張以上才算去過。
"""
import argparse
import csv
import hashlib
import io
import math
import os
import re
import shutil
import sqlite3
import struct
import sys
import time
import zipfile
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from PIL import Image
import pillow_heif
import shapefile
from shapely import STRtree
from shapely.geometry import Point, shape

pillow_heif.register_heif_opener()
Image.MAX_IMAGE_PIXELS = 500_000_000  # 自己的全景照可能很大

PHOTO = {".heic", ".jpeg", ".jpg", ".png", ".gif", ".webp"}
VIDEO = {".mov", ".mp4"}
BOUNDARY = Path(__file__).with_name("town_boundary") / "town.zip"
LANDMARKS = Path(__file__).with_name("landmarks.csv")
ATTRACTIONS = Path(__file__).with_name("attractions.csv")
REACH, ENOUGH = 0.25, 3  # 官方景點：幾公里內、拍幾張以上才算去過
NEAR = 0.01  # 度，約 1 公里。海邊或港口的點可能落在界線外，取最近的鄉鎮


class Towns:
    def __init__(self, path):
        with zipfile.ZipFile(path) as z:
            base = next(n[:-4] for n in z.namelist() if n.startswith("TOWN_MOI_") and n.endswith(".shp"))
            part = {e: io.BytesIO(z.read(f"{base}.{e}")) for e in ("shp", "shx", "dbf")}
        self.names, shapes = [], []
        with shapefile.Reader(**part, encoding="utf-8") as reader:
            for sr in reader.iterShapeRecords():
                self.names.append(tuple(sr.record[k].replace("臺", "台") for k in ("COUNTYNAME", "TOWNNAME")))
                shapes.append(shape(sr.shape.__geo_interface__))
        self.tree = STRtree(shapes)

    def find(self, lat, lon):
        """回傳 (country, region, city)，不在台灣就都是 None。"""
        if lat is None:
            return None, None, None
        p = Point(lon, lat)
        hit = self.tree.query(p, predicate="intersects")
        if not len(hit):
            hit = self.tree.query_nearest(p, max_distance=NEAR)
        return ("台灣", *self.names[hit[0]]) if len(hit) else (None, None, None)


class Landmarks:
    def __init__(self, path):
        with open(path, encoding="utf-8-sig", newline="") as f:
            self.items = [(r["name"].replace("臺", "台"), float(r["latitude"]), float(r["longitude"]),
                           float(r["radius_km"])) for r in csv.DictReader(f)]

    def find(self, lat, lon):
        """回傳範圍內的景點名稱，由小到大排列。"""
        if lat is None:
            return []
        hit = []
        for name, a, o, radius in self.items:
            km = math.hypot(lat - a, (lon - o) * math.cos(math.radians(a))) * 111.2
            if km <= radius:
                hit.append((radius, name))
        return [name for _, name in sorted(hit)]


class Attractions:
    """觀光署的景點只有一個點、沒有範圍，所以每張照片只配給最近的一個。"""

    def __init__(self, path):
        self.items, self.grid = [], defaultdict(list)
        if path.exists():
            with open(path, encoding="utf-8-sig", newline="") as f:
                self.items = [(r["name"], float(r["latitude"]), float(r["longitude"])) for r in csv.DictReader(f)]
        for i, (_, a, o) in enumerate(self.items):
            self.grid[round(a * 100), round(o * 100)].append(i)

    def find(self, lat, lon):
        if lat is None:
            return None
        y, x, best = round(lat * 100), round(lon * 100), (REACH, None)
        for i in (i for dy in (-1, 0, 1) for dx in (-1, 0, 1) for i in self.grid.get((y + dy, x + dx), ())):
            name, a, o = self.items[i]
            best = min(best, (math.hypot(lat - a, (lon - o) * math.cos(math.radians(a))) * 111.2, name), key=lambda b: b[0])
        return best[1]


def misleading(places, towns, landmarks):
    """名稱裡有別的縣市、鄉鎮或景點的名字，例如信義區的「松山文創園區」。

    查詢用關鍵字比對地名，這種名稱會讓「在松山拍了幾張」算錯，所以只放在地圖上，不給模型查。
    """
    words = {w for pair in towns.names for full in pair for w in (full, full[:-1]) if len(w) > 1}
    circles = {name: (a, o, r) for name, a, o, r in landmarks.items}
    out = set()
    for name, (lat, lon) in places.items():
        if name in circles:
            continue
        here = "".join(x or "" for x in towns.find(lat, lon)[1:])
        near = landmarks.find(lat, lon)
        if any(w in name and w not in here for w in words) or any(c in name and c not in near for c in circles):
            out.add(name)
    return out


def read_video_gps(path):
    """從 mov/mp4 的 moov 區塊找 ISO 6709 座標，例如 +22.6273+120.3014/。"""
    with open(path, "rb") as f:
        size, pos = path.stat().st_size, 0
        while pos + 8 <= size:
            f.seek(pos)
            length, kind = struct.unpack(">I4s", f.read(8))
            if length == 1:
                length = struct.unpack(">Q", f.read(8))[0]
            if kind == b"moov":
                f.seek(pos)
                m = re.search(rb"([+-]\d{2}\.\d+)([+-]\d{3}\.\d+)[+\-/]", f.read(length or size - pos))
                return (float(m[1]), float(m[2])) if m else (None, None)
            if length < 8:
                break
            pos += length
    return None, None


def to_degree(dms, ref):
    d, m, s = (float(x) for x in dms)
    value = d + m / 60 + s / 3600
    return -value if ref in ("S", "W") else value


def read_exif(path):
    """回傳 (拍攝時間, 緯度, 經度)，讀不到的是 None。"""
    with Image.open(path) as im:
        exif = im.getexif()
    taken = lat = lon = None
    raw = exif.get_ifd(0x8769).get(0x9003)
    if raw:
        try:
            taken = datetime.strptime(str(raw).strip("\x00 "), "%Y:%m:%d %H:%M:%S")
        except ValueError:
            pass
    gps = exif.get_ifd(0x8825)
    try:
        lat, lon = to_degree(gps[2], gps[1]), to_degree(gps[4], gps[3])
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        lat = lon = None
    if lat != lat or lon != lon or (lat == 0 and lon == 0):  # NaN 或 0,0 視為沒有 GPS
        lat = lon = None
    return taken, lat, lon


def read_file(path):
    """回傳 (拍攝時間, 緯度, 經度, 錯誤訊息)。"""
    try:
        if path.suffix.lower() in VIDEO:
            return None, *read_video_gps(path), None
        return *read_exif(path), None
    except Exception as e:
        return None, None, None, f"{path.name}: {e}"


def time_from_name(path):
    m = re.match(r"(\d{8}_\d{6})", path.stem)
    try:
        return datetime.strptime(m[1], "%Y%m%d_%H%M%S") if m else None
    except ValueError:
        return None


def replace(new, db):
    """換上新資料庫。網頁剛好在讀的時候 Windows 不能換，所以多試幾次。"""
    if db.exists():
        shutil.copyfile(db, db.with_suffix(".prev.db"))
    for left in range(50, -1, -1):
        try:
            return os.replace(new, db)
        except PermissionError:
            if not left:
                sys.exit(f"{db.name} 正被其他程式使用，換不上新資料，原本的資料沒有變")
            time.sleep(0.1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("folders", nargs="+", type=Path)
    ap.add_argument("-o", "--output", type=Path, default=Path("photos.db"))
    ap.add_argument("--exclude", nargs="+", default=[], metavar="資料夾名稱")
    args = ap.parse_args()
    excluded = dict.fromkeys(args.exclude, 0)
    db, found = args.output, set()
    for root in args.folders:
        here = {p.resolve() for p in root.rglob("*")
                if p.suffix.lower() in PHOTO | VIDEO and not p.name.startswith("._")}  # ._ 是 Mac 在外接硬碟留的附屬檔
        if not here:
            sys.exit(f"找不到照片：{root}")
        for p in here - found:  # 資料夾互相包含時不會重複計算
            hit = next((d for d in p.relative_to(root.resolve()).parts[:-1] if d in excluded), None)
            if hit:
                excluded[hit] += 1
            else:
                found.add(p)
    for name, n in excluded.items():
        if not n:
            sys.exit(f"找不到要排除的資料夾：{name}")
        print(f"排除 {name}：{n} 個檔案")
    files = sorted(found)
    towns = Towns(BOUNDARY)
    landmarks, attractions = Landmarks(LANDMARKS), Attractions(ATTRACTIONS)
    # 主檔名相同，或多了 _live 的 .mov 是原況照片的附屬影片，不另外算一支
    stills = {(p.parent, p.stem.lower()) for p in files if p.suffix.lower() in PHOTO}

    keep = [p for p in files if not (
        p.suffix.lower() in VIDEO and (p.parent, p.stem.lower().removesuffix("_live")) in stills)]
    live = len(files) - len(keep)
    with ThreadPoolExecutor(6) as pool:
        info = []
        for item in pool.map(read_file, keep):
            info.append(item)
            if len(info) % 50 == 0 or len(info) == len(keep):
                print(f"進度 {len(info)}/{len(keep)}", flush=True)

    nearest = [attractions.find(lat, lon) for _, lat, lon, _ in info]
    count = Counter(nearest)
    coords = {name: (a, o) for name, a, o in attractions.items if count[name] >= ENOUGH}
    coords.update((name, (a, o)) for name, a, o, _ in landmarks.items)
    hidden = misleading(coords, towns, landmarks)

    rows, paths, visits, failed = [], [], [], []
    for p, (taken, lat, lon, error), official in zip(keep, info, nearest):
        is_video = p.suffix.lower() in VIDEO
        if error:
            failed.append(error)
        taken = taken or time_from_name(p)
        uuid = hashlib.sha1(p.as_posix().encode()).hexdigest()
        paths.append((uuid, str(p)))
        names = landmarks.find(lat, lon)
        if official in coords and official not in names:
            names.append(official)
        visits += [(uuid, n) for n in names]
        rows.append((
            uuid,
            p.name,
            taken.strftime("%Y-%m-%d %H:%M:%S") if taken else None,
            *towns.find(lat, lon), "、".join(n for n in names if n not in hidden) or None,
            lat, lon, int(is_video),
        ))

    new = db.with_suffix(".new.db")
    new.unlink(missing_ok=True)
    con = sqlite3.connect(new)
    with con:
        con.execute("""CREATE TABLE photos (
            uuid TEXT PRIMARY KEY, filename TEXT, taken_at TEXT, country TEXT,
            region TEXT, city TEXT, place_name TEXT, latitude REAL,
            longitude REAL, is_video INTEGER)""")
        con.executemany("INSERT INTO photos VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
        con.execute("CREATE INDEX photos_filename ON photos (filename)")
        # 檔案路徑另外存，只給網頁顯示縮圖用，模型看不到
        con.execute("CREATE TABLE files (uuid TEXT PRIMARY KEY, path TEXT)")
        con.executemany("INSERT INTO files VALUES (?,?)", paths)
        # 給網頁地圖用的景點，包含不給模型查的
        con.execute("CREATE TABLE places (name TEXT PRIMARY KEY, latitude REAL, longitude REAL)")
        con.execute("CREATE TABLE visits (uuid TEXT, name TEXT)")
        been = {n for _, n in visits}
        con.executemany("INSERT INTO places VALUES (?,?,?)", [(n, *at) for n, at in coords.items() if n in been])
        con.executemany("INSERT INTO visits VALUES (?,?)", visits)
        con.execute("CREATE INDEX visits_name ON visits (name)")
        # 記下這次選了什麼，網頁重新匯入時可以直接帶出來
        con.execute("CREATE TABLE source (kind TEXT, value TEXT)")
        con.executemany("INSERT INTO source VALUES (?,?)",
                        [("folder", str(p.resolve())) for p in args.folders] + [("exclude", n) for n in args.exclude])
    n, t, g, c, v = con.execute(
        "SELECT COUNT(*), COUNT(taken_at), COUNT(latitude), COUNT(city), SUM(is_video) FROM photos").fetchone()
    top = con.execute("""SELECT region, city, COUNT(*) AS n FROM photos WHERE city IS NOT NULL
        GROUP BY region, city ORDER BY n DESC LIMIT 20""").fetchall()
    marks = con.execute("SELECT name, COUNT(*) FROM visits GROUP BY 1 ORDER BY 2 DESC").fetchall()
    con.close()
    replace(new, db)
    print(f"總數 {n}（影片 {v}），有時間 {t}，有 GPS {g}，有地名 {c}，略過原況影片 {live}，讀取失敗 {len(failed)}")
    for row in top:
        print("  ", *row)
    print("景點：", "，".join(f"{a} {b}" for a, b in marks) or "無")
    for line in failed[:10]:
        print("  ", line)


if __name__ == "__main__":
    main()
