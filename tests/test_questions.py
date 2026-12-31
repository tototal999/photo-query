"""問句的測試：沒有拍攝時間的照片、「去年到現在」、標籤加問句。

用法：python tests/test_questions.py [程式資料夾]
用假資料，不需要模型檔。假的模型照 v5 模型實際產生過的 SQL 回答，問到沒錄過的問句會列為 FAIL。
"""
import sqlite3
import sys
import tempfile
import urllib.error
from datetime import date
from pathlib import Path

APP = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).parent.parent).resolve()
TMP = tempfile.TemporaryDirectory()
DB = Path(TMP.name) / "photos.db"
sys.path.insert(0, str(APP))
sys.argv = ["app.py", "--db", str(DB)]
import app

fails = total = 0


def qa(name, expected, actual):
    global fails, total
    total += 1
    ok = expected == actual
    fails += not ok
    print(f"QA_RESULT|STATUS:{'PASS' if ok else 'FAIL'}|{name}|EXPECTED:{expected}|ACTUAL:{actual}")


# 每年幾張照片：大前年 1、前年 2、去年 4、今年 3，另外 9 張沒有拍攝時間，比任何一年都多
Y = date.today().year
rows = []
for year, n in ((Y - 3, 1), (Y - 2, 2), (Y - 1, 4), (Y, 3)):
    rows += [(f"{year}-{i}", f"{year}_{i}.jpg", f"{year}-01-01 00:0{i}:00", "台灣", "台南市", "安平區", None, 23.0, 120.16, 0) for i in range(n)]
rows += [(f"none-{i}", f"none{i}.jpg", None, None, None, None, None, None, None, 0) for i in range(9)]
# #家人：前年 2 張、去年 1 張、沒有時間的 3 張
FAMILY = [f"{Y - 2}-0", f"{Y - 2}-1", f"{Y - 1}-0", "none-0", "none-1", "none-2"]
con = sqlite3.connect(DB)
with con:
    con.execute("""CREATE TABLE photos (uuid TEXT PRIMARY KEY, filename TEXT, taken_at TEXT, country TEXT, region TEXT,
        city TEXT, place_name TEXT, latitude REAL, longitude REAL, is_video INTEGER)""")
    con.executemany("INSERT INTO photos VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    con.execute("CREATE TABLE files (uuid TEXT PRIMARY KEY, path TEXT)")
    con.executemany("INSERT INTO files VALUES (?,?)", [(r[0], "/" + r[1]) for r in rows])
    con.execute("CREATE TABLE auto_tags (uuid TEXT, tag TEXT, PRIMARY KEY (uuid, tag))")
    con.executemany("INSERT INTO auto_tags VALUES (?, '家人')", [(u,) for u in FAMILY])
con.close()
app.TAGS = Path(TMP.name) / "tags.db"

YEAR = "strftime('%Y', taken_at)"
LAST = f"{YEAR} = strftime('%Y', 'now', 'localtime', 'start of year', '-1 year')"
MODEL = {  # v5 模型實際的回答
    "哪一年拍最少照片": f"SELECT {YEAR} AS y, COUNT(*) AS n FROM photos WHERE is_video = 0 GROUP BY y ORDER BY n ASC LIMIT 1;",
    "拍最多照片的月份": "SELECT strftime('%Y-%m', taken_at) AS ym, COUNT(*) AS n FROM photos WHERE is_video = 0 GROUP BY ym ORDER BY n DESC LIMIT 1;",
    "從去年到現在拍了幾張照片": f"SELECT COUNT(*) FROM photos WHERE is_video = 0 AND {LAST};",
    "去年去過哪些地方": f"SELECT region, COUNT(*) AS n FROM photos WHERE is_video = 0 AND {LAST} AND region IS NOT NULL GROUP BY region ORDER BY region;",
    "列出去年去過哪些地方的照片": f"SELECT filename, taken_at FROM photos WHERE is_video = 0 AND {LAST} ORDER BY taken_at;",
}
use_model = False


def fake_model(url, system, question):
    if not use_model:
        raise urllib.error.URLError("基本版")
    return MODEL.get(question, f"SELECT '沒錄過：{question}';"), "stop"


app.ask = fake_model


def value(q):
    r = app.answer(q)
    return r.get("value", r["kind"])


def table(q):
    r = app.answer(q)
    return [tuple(x) for x in r["rows"]] if "rows" in r else r["kind"]


print("== 1. 沒有拍攝時間的照片不參加排名")
qa("哪一年拍最多照片", [(str(Y - 1), 4)], table("哪一年拍最多照片"))
qa("哪個月拍最多照片", [(f"{Y - 1}-01", 4)], table("哪個月拍最多照片"))
qa("哪一天拍最多照片", [(f"{Y - 1}-01-01", 4)], table("哪一天拍最多照片"))
qa("照片最多的前2個年份", [(str(Y - 1), 4), (str(Y), 3)], table("照片最多的前2個年份"))
use_model = True
qa("模型：哪一年拍最少照片", [(str(Y - 3), 1)], table("哪一年拍最少照片"))
qa("模型：拍最多照片的月份", [(f"{Y - 1}-01", 4)], table("拍最多照片的月份"))
use_model = False
qa("每年各拍了幾張照片：沒有時間的仍列一列，合計才對得上", 19, sum(n for _, n in table("每年各拍了幾張照片")))
qa("哪個縣市拍最多照片：不受影響", [("台南市", 10)], table("哪個縣市拍最多照片"))

print("== 2. 「去年到現在」包含今年")
for q, n in (("去年到現在拍了幾張照片", 7), ("去年至今拍了幾張照片", 7), ("去年以來拍了幾張照片", 7), ("去年到目前為止拍了幾張照片", 7),
             ("前年以來拍了幾張照片", 9), ("大前年到現在拍了幾張照片", 10), ("從去年到現在拍了幾張照片", 7), ("去年開始到現在拍了幾張照片", 7),
             ("去年拍了幾張照片", 4), ("去年一整年拍了幾張照片", 4), ("今年到現在拍了幾張照片", 3), ("今年以來拍了幾張照片", 3)):
    qa(q, n, value(q))
qa("去年至今年拍了幾張照片：看不懂就不猜", "unsure", value("去年至今年拍了幾張照片"))

print("== 3. 標籤加問句")
for q, n in (("#家人 去年拍了多少", 1), ("#家人 去年拍了多少？", 1), ("#家人 前年拍了幾張", 2), ("#家人 有多少", 6), ("#家人去年拍了多少", 1),
             ("#家人去年拍了幾張", 1), ("#家人在台南拍了幾張", 3), ("#家人台南拍了幾張", 3), ("#家人 去年到現在拍了多少", 1)):
    qa(q, n, value(q))
qa("#家人 哪一年最多", [(str(Y - 2), 2)], table("#家人 哪一年最多"))
for q, n in (("#家人", 6), ("#家人 去年", 1), ("#家人 前年的", 2), ("#家人 前年有哪些", 2), ("#家人的照片", 6), ("#家人 最早的一張照片", 1), ("#家人 在台南？", 3), ("#家人 最早是什麼時候？", 1)):
    qa(f"{q}：列出照片", ("gallery", n), (lambda r: (r["kind"], len(r.get("items", []))))(app.answer(q)))
for q in ("#家人們", "#家人們 去年拍了幾張", "#家人們去年拍了幾張", "#家人和朋友"):
    r = app.answer(q)
    qa(f"{q}：說沒有這個標籤", "notag", r["kind"])
use_model = True
qa("模型：#家人 去年去過哪些地方？", [("台南市", 1)], table("#家人 去年去過哪些地方？"))

print(f"共 {total} 項，FAIL {fails} 項")
TMP.cleanup()
sys.exit(bool(fails))
