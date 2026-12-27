"""產生假的照片資料庫 fake.db。日期以執行當天往回推，評估當天要重建。

用法：python fake_db.py [fake.db]
2025 年以前的資料每次都相同，2026 年起的資料隨執行日期變動。
"""
import random
import sqlite3
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

# (country, region, city, 緯度, 經度, 權重, 景點)
PLACES = [
    ("台灣", "高雄市", "鼓山區", 22.65, 120.27, 6, None),
    ("台灣", "高雄市", "三民區", 22.65, 120.31, 6, None),
    ("台灣", "高雄市", "旗津區", 22.59, 120.28, 6, "旗後燈塔"),
    ("台灣", "高雄市", "美濃區", 22.90, 120.54, 6, None),
    ("台灣", "台南市", "中西區", 22.99, 120.20, 6, None),
    ("台灣", "台南市", "安平區", 23.00, 120.16, 6, None),
    ("台灣", "屏東縣", "恆春鎮", 22.00, 120.74, 6, "墾丁"),
    ("台灣", "屏東縣", "琉球鄉", 22.34, 120.37, 6, "小琉球"),
    ("台灣", "台北市", "信義區", 25.03, 121.56, 6, "台北101"),
    ("台灣", "台北市", "大安區", 25.03, 121.54, 6, None),
    ("台灣", "新北市", "瑞芳區", 25.11, 121.84, 6, "九份"),
    ("台灣", "台中市", "西屯區", 24.18, 120.62, 6, None),
    ("台灣", "嘉義縣", "阿里山鄉", 23.44, 120.74, 6, "阿里山"),
    ("台灣", "嘉義市", "東區", 23.48, 120.46, 6, None),
    ("台灣", "南投縣", "魚池鄉", 23.87, 120.93, 6, "日月潭"),
    ("台灣", "花蓮縣", "花蓮市", 23.98, 121.60, 6, None),
    ("台灣", "花蓮縣", "秀林鄉", 24.16, 121.62, 6, "太魯閣"),
    ("台灣", "台東縣", "台東市", 22.76, 121.14, 6, None),
    ("台灣", "台東縣", "池上鄉", 23.12, 121.22, 6, None),
    ("台灣", "宜蘭縣", "礁溪鄉", 24.83, 121.77, 6, None),
    ("日本", "東京都", "新宿区", 35.69, 139.70, 6, None),
    ("日本", "京都府", "京都市", 35.01, 135.77, 6, None),
    ("日本", "大阪府", "堺市", 34.57, 135.48, 6, None),
    ("日本", "北海道", "札幌市", 43.06, 141.35, 6, None),
    ("韓國", "首爾特別市", "中區", 37.56, 126.98, 6, None),
    (None, None, None, 10.00, 115.00, 6, None),   # 有 GPS，沒有地名
    (None, None, None, None, None, 45, None),     # 沒有 GPS，刻意比任何縣市都多，漏掉 IS NOT NULL 就會答錯
    # 同一個鄉鎮但不在景點範圍內，把景點當成鄉鎮來查就會答錯
    ("台灣", "屏東縣", "恆春鎮", 22.06, 120.80, 6, None),
    ("台灣", "屏東縣", "車城鄉", 22.05, 120.70, 6, "海生館"),
    ("台灣", "南投縣", "魚池鄉", 23.87, 120.95, 6, "九族文化村、日月潭"),
    ("台灣", "南投縣", "魚池鄉", 23.93, 120.88, 6, None),
    ("台灣", "新北市", "瑞芳區", 25.11, 121.81, 6, None),
    ("台灣", "台北市", "信義區", 25.04, 121.58, 6, None),
]
WEIGHTS = [p[5] for p in PLACES]
BASE_START, BASE_END = date(2015, 1, 1), date(2025, 12, 31)
BASE_ROWS = 6000
BY_CITY = {p[2]: p for p in PLACES if p[2]}


def random_day(rng, start, end):
    return start + timedelta(days=rng.randint(0, (end - start).days))


def windows(today):
    """相對時間題會用到的區間，每個地點在每個區間都保證有照片和影片。"""
    month = today.replace(day=1)
    last_month_end = month - timedelta(days=1)
    return [
        (today, today),
        (today - timedelta(days=1),) * 2,
        (today - timedelta(days=2),) * 2,
        (today - timedelta(days=6), today),
        (today - timedelta(days=29), today),
        (month, today),
        (last_month_end.replace(day=1), last_month_end),
        (date(today.year, 1, 1), today),
        (date(today.year - 1, 1, 1), date(today.year - 1, 12, 31)),
        (date(today.year - 2, 1, 1), date(today.year - 2, 12, 31)),
    ]


def extra_places(tests):
    """考題自己帶的地點（test3.jsonl 的 place 欄位），假資料庫要另外加上去才有答案。"""
    return [tuple(p) for p in dict.fromkeys(tuple(t["place"]) for t in tests if t.get("place"))]


def build(path, now=None, extra=()):
    now = now or datetime.now()
    today = now.date()
    used, rows = set(), []

    def add(rng, start, end, place, is_video, at=None):
        while True:
            if at:
                taken = at
                break
            day = random_day(rng, start, end)
            taken = datetime.combine(day, time()) + timedelta(seconds=rng.randrange(86400))
            if day == today and taken > now:  # 不產生未來的照片
                taken = datetime.combine(day, time()) + timedelta(
                    seconds=rng.randint(0, now.hour * 3600 + now.minute * 60 + now.second))
            if taken not in used:
                break
            if day == today and now.time() < time(0, 10):
                sys.exit("剛過午夜，今天的時間不夠分配，請 10 分鐘後再執行")
        used.add(taken)
        country, region, city, lat, lon, _, mark = place
        if lat is not None and rng:
            lat, lon = round(lat + rng.uniform(-0.01, 0.01), 5), round(lon + rng.uniform(-0.01, 0.01), 5)
        ext = "mov" if is_video else "heic"
        rows.append((f"fake-{len(rows):05d}", f"{taken:%Y%m%d_%H%M%S}.{ext}", f"{taken:%Y-%m-%d %H:%M:%S}",
                     country, region, city, mark, lat, lon, int(is_video)))

    # 刻意安排頭尾：最早、最新的那一筆是另一種類型，漏掉照片或影片條件就會答錯
    now = now.replace(microsecond=0)
    last_year = today.year - 1
    for at, city, is_video in [
        (datetime(2015, 1, 1, 0, 0, 1), "三民區", False),
        (datetime(2015, 1, 1, 0, 0, 2), "新宿区", True),
        (datetime(2021, 1, 1, 0, 0, 1), "西屯區", True),
        (datetime(last_year, 12, 31, 23, 59, 59), "信義區", False),
        (now - timedelta(seconds=1), "鼓山區", False),
        (now, "中西區", True),
    ]:
        used.add(at)
        add(None, None, None, BY_CITY[city], is_video, at)

    rng = random.Random(3407)
    # 刻意讓最多的月份明顯領先，避免同分
    for start, end, k in [(date(2018, 7, 1), date(2018, 7, 31), 200),
                          (date(last_year, 10, 1), date(last_year, 10, 31), 60)]:
        for place in rng.choices(PLACES, WEIGHTS, k=k):
            add(rng, start, end, place, False)
    for place in rng.choices(PLACES, WEIGHTS, k=BASE_ROWS):
        add(rng, BASE_START, BASE_END, place, rng.random() < 0.2)

    rng = random.Random(today.toordinal())
    recent = date(2026, 1, 1)
    if today >= recent:
        for place in rng.choices(PLACES, WEIGHTS, k=(today - recent).days + 1):
            add(rng, recent, today, place, rng.random() < 0.2)
    for start, end in windows(today):
        for place in PLACES:
            for is_video, low, high in ((0, 3, 5), (1, 1, 2)):
                for _ in range(rng.randint(low, high)):
                    add(rng, start, end, place, is_video)

    rng = random.Random(f"extra {today}")  # 最後才加，不影響上面的內容
    for country, region, city, lat, lon, mark in extra:
        place = (country, region, city, lat, lon, 0, mark)
        for _ in range(rng.randint(70, 110)):
            add(rng, BASE_START, BASE_END, place, rng.random() < 0.25)
        for start, end in windows(today):
            for is_video, low, high in ((0, 2, 5), (1, 1, 3)):
                for _ in range(rng.randint(low, high)):
                    add(rng, start, end, place, is_video)

    path = Path(path)
    path.unlink(missing_ok=True)
    con = sqlite3.connect(path)
    with con:
        con.execute("""CREATE TABLE photos (
            uuid TEXT PRIMARY KEY, filename TEXT, taken_at TEXT, country TEXT,
            region TEXT, city TEXT, place_name TEXT, latitude REAL,
            longitude REAL, is_video INTEGER)""")
        con.executemany("INSERT INTO photos VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    con.close()
    return len(rows)


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else "fake.db"
    print(f"完成：{out}，{build(out)} 筆，日期算到 {date.today()}")
