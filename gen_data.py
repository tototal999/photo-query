"""產生 train.jsonl（825 筆）和 valid.jsonl（105 筆）。

前 300＋50 筆和 v1 完全相同，後面 75＋10 筆是 v2 針對 v1 弱點補的（EXTRA），
再後面 150＋15 筆是 v3 補的景點名稱（SPOTS），接著 150＋15 筆是 v4 補的日子和數字地名（DAYS），
最後 150＋15 筆是 v5 補的總數和節日（TOTALS）。

用法：python fake_db.py && python gen_data.py
- system prompt 讀 system_prompt.txt，與 eval.py 共用。
- 每句 SQL 都先在 fake.db 跑過才收錄。
- 問句與 test 太像的不收；地點或年份的 SQL 與 test 完全相同的也不收。
"""
import csv
import json
import random
import re
import sqlite3
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path

HERE = Path(__file__).parent
SEED = 3407
# 類別: (train 筆數, valid 筆數)
BUDGET = {
    "計數": (15, 2), "地點": (45, 8), "固定時間": (40, 7), "相對時間": (45, 7), "時間加地點": (35, 6),
    "列表": (30, 5), "最早最新": (25, 4), "分組統計": (20, 3), "哪個最多": (15, 3), "答不出來": (30, 5),
}
# v2 補的類別，接在原本的資料後面產生，所以不影響上面的內容
EXTRA = {"年份前後": (15, 2), "週末平日": (15, 2), "兩段時間合計": (15, 2), "排序說法": (15, 2), "檔案資訊": (15, 2)}
# v3 補的類別：名稱從官方景點清單抽，讓模型學會「不認識的名稱也是地名」
SPOTS = {"景點名稱": (120, 12), "景點對照": (30, 3)}
# v4 補的類別：v3 練完後退步的說法
DAYS = {"星期幾": (60, 6), "每年某天": (35, 4), "數字地名": (35, 3), "沒有地點": (20, 2)}
# v5 補的類別：問總數原本只有 8 筆，節日名稱要直接教日期
TOTALS = {"問總數": (50, 5), "節日": (45, 4), "算不出來": (20, 2), "年份加週末": (15, 2), "每月每年": (15, 2), "十分": (5, 0)}
FREE_SQL = {"問總數", "節日"}  # 這兩類本來就只有幾種答案，不限制同一句 SQL 的次數
MAX_SIM_TEST, MAX_SIM_VALID, MAX_SIM_TRAIN = 0.80, 0.86, 0.95
MAX_SAME_SQL = 4

rng = random.Random(SEED)
pick = rng.choice

# ---------- SQL ----------
PHOTO, VIDEO = "is_video = 0", "is_video = 1"
YEAR, MONTH, DAY = "strftime('%Y', taken_at)", "strftime('%Y-%m', taken_at)", "date(taken_at)"
THIS_YEAR = "strftime('%Y', 'now', 'localtime')"


def last_year(n):
    return f"strftime('%Y', 'now', 'localtime', 'start of year', '-{n} year')"


def where(conds):
    conds = [c for c in conds if c]
    return " WHERE " + " AND ".join(conds) if conds else ""


def count(*conds):
    return f"SELECT COUNT(*) FROM photos{where(conds)};"


def listing(*conds, desc=False, limit=None):
    return (f"SELECT filename, taken_at FROM photos{where(conds)} ORDER BY taken_at"
            f"{' DESC' if desc else ''}{f' LIMIT {limit}' if limit else ''};")


def group(col, alias, *conds, top=None):
    """top=None 是分組統計，top=N 是前 N 名。"""
    head = f"{col} AS {alias}" if alias else col
    if col in ("country", "region", "city"):
        conds += (f"{col} IS NOT NULL",)
    order = f"n DESC LIMIT {top}" if top else alias or col
    return f"SELECT {head}, COUNT(*) AS n FROM photos{where(conds)} GROUP BY {alias or col} ORDER BY {order};"


# ---------- 詞彙 ----------
COUNTRIES = ["日本", "韓國", "台灣", "泰國", "越南", "美國", "香港", "新加坡", "法國", "澳洲"]
PLACES = [
    "高雄", "台南", "屏東", "台北", "新北", "桃園", "新竹", "苗栗", "台中", "彰化", "南投", "雲林", "嘉義",
    "宜蘭", "花蓮", "台東", "澎湖", "金門", "基隆", "鼓山", "左營", "美濃", "旗山", "安平", "恆春", "東港",
    "瑞芳", "淡水", "板橋", "信義區", "西屯", "埔里", "礁溪", "池上", "霧台", "六龜", "彌陀", "北門",
    "墾丁", "日月潭", "九份", "小琉球", "清境", "杉林溪", "奮起湖", "太魯閣", "台北101", "奇美博物館",
    "旗後燈塔", "金瓜石", "十分", "四重溪", "海生館", "車埕", "多良",
    "東京", "大阪", "京都", "北海道", "札幌", "福岡", "名古屋", "首爾", "釜山", "曼谷",
]
CN = {1: "一", 2: "二", 3: "三", 4: "四", 5: "五", 6: "六", 7: "七", 8: "八", 9: "九", 10: "十", 11: "十一", 12: "十二"}


def like(word):
    word = word.replace("臺", "台")
    return f"(region LIKE '%{word}%' OR city LIKE '%{word}%' OR place_name LIKE '%{word}%')"


def place():
    """回傳 (問句裡的地名, 條件)。"""
    r = rng.random()
    if r < 0.05:
        return pick(["國外", "台灣以外的地方"]), "country NOT LIKE '%台灣%'"
    if r < 0.13:
        a, b = rng.sample(PLACES, 2)
        return pick([f"{a}和{b}", f"{a}跟{b}", f"{a}或{b}"]), f"({like(a)} OR {like(b)})"
    if r < 0.3:
        c = pick(COUNTRIES)
        return c, f"country LIKE '%{c}%'"
    p = pick(PLACES)
    shown = p.replace("台", "臺") if p.startswith("台") and rng.random() < 0.3 else p
    return shown, like(p)


def media():
    """回傳 (名詞, 量詞, 動詞, 條件)。"""
    if rng.random() < 0.65:
        return "照片", "張", "拍", PHOTO
    return "影片", pick(["支", "部"]), pick(["錄", "拍"]), VIDEO


def fixed_time():
    y, m = rng.randint(2015, 2025), rng.randint(1, 12)
    kind = rng.randrange(14)
    if kind <= 2:
        return pick([f"{y}年", f"{y} 年", f"{y}"]) , f"{YEAR} = '{y}'"
    if kind <= 5:
        return pick([f"{y}年{m}月", f"{y} 年 {m} 月", f"{y}年{CN[m]}月", f"{y}/{m:02d}"]), f"{MONTH} = '{y}-{m:02d}'"
    if kind == 6:
        d = rng.randint(1, 28)
        return pick([f"{y}年{m}月{d}日", f"{y}/{m}/{d}"]), f"{DAY} = '{y}-{m:02d}-{d:02d}'"
    if kind == 7:
        a = rng.randint(2015, 2022)
        b = a + rng.randint(1, 3)
        return pick([f"{a}年到{b}年", f"{a}~{b}年間", f"從{a}到{b}年"]), f"{YEAR} BETWEEN '{a}' AND '{b}'"
    if kind == 8:
        name, a, b = pick([("上半年", 1, 6), ("下半年", 7, 12), ("第一季", 1, 3), ("第二季", 4, 6), ("第三季", 7, 9), ("第四季", 10, 12)])
        return f"{y}年{name}", f"{MONTH} BETWEEN '{y}-{a:02d}' AND '{y}-{b:02d}'"
    if kind == 13:
        a = rng.randint(1, 9)
        b = a + rng.randint(1, 3)
        return pick([f"{y}年{a}月到{b}月", f"{y}年{a}~{b}月", f"{y}年{CN[a]}月至{CN[b]}月"]), f"{MONTH} BETWEEN '{y}-{a:02d}' AND '{y}-{b:02d}'"
    if kind == 9:
        y = max(y, 2017)
        return pick([(f"{y}年以後（含{y}年）", f"{YEAR} >= '{y}'"), (f"{y}年之前（不含{y}年）", f"{YEAR} < '{y}'")])
    if kind == 10:
        return pick([f"每年{m}月", f"歷年{CN[m]}月"]), f"strftime('%m', taken_at) = '{m:02d}'"
    if kind == 11:
        w = rng.randrange(7)
        return pick([
            (f"{pick(['星期', '禮拜'])}{'日一二三四五六'[w]}", f"strftime('%w', taken_at) = '{w}'"),
            (pick(["週末", "假日六日"]), "strftime('%w', taken_at) IN ('0', '6')"),
        ])
    return pick([
        ("晚上八點以後", "strftime('%H', taken_at) >= '20'"),
        ("晚上九點之後", "strftime('%H', taken_at) >= '21'"),
        ("早上八點以前", "strftime('%H', taken_at) < '08'"),
        ("清晨六點前", "strftime('%H', taken_at) < '06'"),
        ("每年元旦", "strftime('%m-%d', taken_at) = '01-01'"),
        ("每年 12 月 31 日", "strftime('%m-%d', taken_at) = '12-31'"),
        ("歷年情人節 2 月 14 日", "strftime('%m-%d', taken_at) = '02-14'"),
    ])


def relative_time():
    kind = rng.randrange(12)
    if kind <= 4:
        words, cond = pick([
            (["今年", "今年以來", "今年到目前為止"], f"{YEAR} = {THIS_YEAR}"),
            (["去年", "去年一整年", "去年整年"], f"{YEAR} = {last_year(1)}"),
            (["前年"], f"{YEAR} = {last_year(2)}"),
            (["大前年"], f"{YEAR} = {last_year(3)}"),
        ])
        return pick(words), cond
    if kind <= 7:
        words, cond = pick([
            (["這個月", "本月", "這個月到現在"], f"{MONTH} = strftime('%Y-%m', 'now', 'localtime')"),
            (["上個月", "上月"], f"{MONTH} = strftime('%Y-%m', 'now', 'localtime', 'start of month', '-1 month')"),
            (["上上個月"], f"{MONTH} = strftime('%Y-%m', 'now', 'localtime', 'start of month', '-2 month')"),
        ])
        return pick(words), cond
    if kind <= 9:
        words, cond = pick([
            (["今天", "今日"], f"{DAY} = date('now', 'localtime')"),
            (["昨天", "昨日"], f"{DAY} = date('now', 'localtime', '-1 day')"),
            (["前天"], f"{DAY} = date('now', 'localtime', '-2 day')"),
            (["大前天"], f"{DAY} = date('now', 'localtime', '-3 day')"),
        ])
        return pick(words), cond
    if kind == 10:
        n = pick([3, 5, 7, 10, 14, 15, 30, 60, 90, 100])
        word = CN.get(n, str(n)) if rng.random() < 0.4 else str(n)
        return pick([f"最近{word}天", f"最近 {word} 天", f"近{word}天"]), f"{DAY} > date('now', 'localtime', '-{n} day')"
    m = rng.randint(1, 12)
    word, base = pick([("今年", THIS_YEAR), ("去年", last_year(1)), ("前年", last_year(2))])
    return f"{word}{pick([str(m), CN[m]])}月", f"{MONTH} = {base} || '-{m:02d}'"


def any_time():
    return fixed_time() if rng.random() < 0.45 else relative_time()


# ---------- 各類題目 ----------
def q_count():
    noun, unit, verb, cond = media()
    has_gps, gps = pick([(None, None), (True, "latitude IS NOT NULL"), (False, "latitude IS NULL")])
    if gps is None:
        return pick([
            f"我總共{verb}過幾{unit}{noun}", f"全部的{noun}數量是多少", f"{noun}有幾{unit}", f"算一下{noun}總數",
            f"資料庫裡面{noun}一共幾{unit}", f"到目前為止{verb}了多少{noun}", f"{noun}的總數",
        ]), count(cond)
    if rng.random() < 0.15:
        return pick(["所有檔案總共幾個，照片影片都算", "照片加影片一共有多少", "不分照片影片，全部有幾筆"]), count()
    return (pick([
        f"有記錄到位置的{noun}有幾{unit}", f"多少{noun}有 GPS", f"帶有地點資訊的{noun}數量", f"有座標的{noun}總共幾{unit}",
    ]) if has_gps else pick([
        f"沒有地點的{noun}有幾{unit}", f"多少{noun}沒有定位", f"缺少 GPS 的{noun}數量", f"沒記錄位置的{noun}共幾{unit}",
    ])), count(cond, gps)


def short(t="", tc=None, p="", pc=None):
    """省略「照片」「影片」的短問法：張指照片，支指影片。"""
    unit, verb, cond = pick([("張", "拍", PHOTO), ("張", "拍", PHOTO), ("支", "錄", VIDEO)])
    at = f"在{p}" if p else ""
    return pick([f"{t}{at}{verb}了幾{unit}", f"{t}{at}總共{verb}幾{unit}", f"{t}{at}{verb}了多少{unit}", f"{t}{at}有{verb}幾{unit}嗎"]), count(cond, pc, tc)


def q_place():
    noun, unit, verb, cond = media()
    p, pc = place()
    if rng.random() < 0.15:
        return short(p=p, pc=pc)
    return pick([
        f"在{p}{verb}了幾{unit}{noun}", f"{p}有幾{unit}{noun}", f"{noun}裡面有多少是在{p}{verb}的", f"{p}{verb}的{noun}總共有幾{unit}",
        f"我去{p}{verb}了多少{noun}", f"查{p}的{noun}數", f"地點在{p}的{noun}有幾{unit}", f"{p}那邊{verb}過多少{unit}{noun}",
        f"{noun}在{p}{verb}的有幾{unit}", f"{p}{noun}總數", f"多少{unit}{noun}是{p}{verb}的",
    ]), count(cond, pc)


def q_time(source):
    noun, unit, verb, cond = media()
    t, tc = source()
    if rng.random() < 0.15:
        return short(t, tc)
    return pick([
        f"{t}{verb}了幾{unit}{noun}", f"{t}的{noun}有多少{unit}", f"{t}總共{verb}了多少{noun}", f"{noun}在{t}{verb}了幾{unit}",
        f"{t}{verb}的{noun}數量", f"{t}一共有幾{unit}{noun}", f"查一下{t}{noun}有幾{unit}", f"我{t}{verb}了多少{unit}{noun}",
        f"{t}{noun}總數是多少",
    ]), count(cond, tc)


def q_time_place():
    noun, unit, verb, cond = media()
    p, pc = place()
    t, tc = any_time()
    if rng.random() < 0.15:
        return short(t, tc, p, pc)
    return pick([
        f"{t}在{p}{verb}了多少{unit}{noun}", f"{p}{t}的{noun}有幾{unit}", f"{t}去{p}總共{verb}了幾{unit}{noun}", f"在{p}{verb}的{noun}，{t}有幾{unit}",
        f"{t}{p}{noun}數量", f"我{t}到{p}{verb}了幾{unit}{noun}", f"{t}{verb}的{noun}有多少{unit}是在{p}",
    ]), count(cond, pc, tc)


def q_list():
    noun, unit, verb, cond = media()
    p, pc = place()
    t, tc = any_time()
    label, conds = pick([(f"{t}在{p}{verb}的", (pc, tc)), (f"{t}{verb}的", (tc,)), (f"{t}{verb}的", (tc,)), (f"在{p}{verb}的", (pc,)),
                         (f"{t}沒有地點的", ("latitude IS NULL", tc))])
    order = rng.random()
    if order < 0.2:
        return f"{pick(['列出', '顯示'])}{label}{noun}，{pick(['最新的排前面', '時間由近到遠', '新的在前'])}", listing(cond, *conds, desc=True)
    if order < 0.35:
        return f"{pick(['列出', '顯示'])}{label}{noun}，{pick(['最舊的排前面', '按拍攝時間由早到晚', '照日期順序'])}", listing(cond, *conds)
    return pick([
        f"列出{label}{noun}", f"{label}{noun}有哪些", f"我想看{label}{noun}", f"顯示{label}所有{noun}", f"找出{label}{noun}",
        f"{label}{noun}清單", f"把{label}{noun}都找出來", f"有哪些{noun}是{label}",
    ]), listing(cond, *conds)


def q_extreme():
    noun, unit, verb, cond = media()
    label, conds = "", ()
    r = rng.random()
    if r < 0.4:
        p, pc = place()
        label, conds = pick([f"在{p}{verb}的", f"{p}的"]), (pc,)
    elif r < 0.65:
        t, tc = relative_time() if rng.random() < 0.5 else (lambda y: (f"{y}年", f"{YEAR} = '{y}'"))(rng.randint(2015, 2025))
        label, conds = f"{t}", (tc,)
    n = pick([1, 1, 1, 2, 3, 5, 10, 20])
    if n == 1:
        if rng.random() < 0.5:
            return pick([f"{label}最早的{noun}是哪{unit}", f"{label}第一{unit}{noun}是哪個", f"{label}最舊的一{unit}{noun}是哪{unit}",
                         f"{label}{noun}最早是什麼時候{verb}的"]), listing(cond, *conds, limit=1)
        return pick([f"{label}最後一{unit}{noun}是哪個", f"{label}最近的一{unit}{noun}", f"找{label}最新的那{unit}{noun}",
                     f"{label}{noun}最後一次是什麼時候{verb}的"]), listing(cond, *conds, desc=True, limit=1)
    label = label.removesuffix("的") if label.startswith("在") is False else label
    word = f"{n}" if rng.random() < 0.6 else {2: "兩", 3: "三", 5: "五", 10: "十", 20: "二十"}[n]
    if rng.random() < 0.35:
        return pick([f"{label}最早的{word}{unit}{noun}", f"列出{label}最舊{word}{unit}{noun}", f"{label}前{word}{unit}{noun}，從最早的開始"]), listing(cond, *conds, limit=n)
    return pick([f"{label}最新{word}{unit}{noun}", f"給我{label}最近{word}{unit}{noun}", f"{label}最後{word}{unit}{noun}是哪些"]), listing(cond, *conds, desc=True, limit=n)


def scope():
    """分組題的範圍：無、時間或地點。回傳 (詞, 條件, 種類)。"""
    r = rng.random()
    if r < 0.35:
        return "", (), None
    if r < 0.75:
        t, tc = pick([
            lambda: (lambda y: (f"{y}年", f"{YEAR} = '{y}'"))(rng.randint(2015, 2025)),
            lambda: ("今年", f"{YEAR} = {THIS_YEAR}"), lambda: ("去年", f"{YEAR} = {last_year(1)}"),
            lambda: ("前年", f"{YEAR} = {last_year(2)}"),
        ])()
        return t, (tc,), "time"
    p = pick(["高雄", "台南", "屏東", "台北", "花蓮", "台東", "南投", "嘉義", "新北", "宜蘭"])
    return p, (like(p),), "place"


def group_dim(kind):
    dims = [("年", YEAR, "y"), ("月", MONTH, "ym"), ("縣市", "region", None), ("鄉鎮", "city", None), ("國家", "country", None)]
    if kind == "time":
        dims = [d for d in dims if d[0] != "年"]
    if kind == "place":
        dims = [d for d in dims if d[0] in ("年", "月", "鄉鎮")]
    return pick(dims)


def q_group():
    noun, unit, verb, cond = media()
    s, conds, kind = scope()
    if rng.random() < 0.12:
        return pick([f"{s}照片跟影片各多少", f"{s}照片影片分開算各有幾個"]), group("is_video", None, *conds)
    name, col, alias = group_dim(kind)
    each = {"年": ["每年", "各年度"], "月": ["每個月", "各月份"], "縣市": ["每個縣市", "各個城市"],
            "鄉鎮": ["每個鄉鎮", "各鄉鎮市區"], "國家": ["各個國家", "不同國家"]}[name]
    e = pick(each)
    return pick([f"{s}{e}{verb}了幾{unit}{noun}", f"統計{s}{e}的{noun}數", f"{s}{e}的{noun}各有多少{unit}", f"{s}{noun}依{name}統計",
                 f"{s}{noun}數量按{name}分開列"]), group(col, alias, cond, *conds)


def q_top():
    noun, unit, verb, cond = media()
    s, conds, kind = scope()
    if rng.random() < 0.2:
        name, col, alias = "天", DAY, "d"
    else:
        name, col, alias = group_dim(kind)
    which = {"年": "哪年", "月": "哪個月", "縣市": pick(["哪個縣市", "哪個城市"]), "鄉鎮": pick(["哪個鄉鎮", "哪一區"]),
             "國家": "哪國", "天": "哪一天"}[name]
    if rng.random() < 0.65:
        return pick([f"{s}{which}{verb}的{noun}最多", f"{s}{noun}最多是在{which}", f"{s}{which}{noun}數量最高",
                     f"{s}我在{which}{verb}最多{noun}"]), group(col, alias, cond, *conds, top=1)
    n = pick([2, 3, 5, 10])
    word = {2: "兩", 3: "三", 5: "五", 10: "十"}[n]
    label = {"年": "年份", "月": "月份", "天": "日子"}.get(name, name)
    return pick([f"{s}{noun}最多的{word}個{label}", f"{s}{noun}數量前{word}名的{label}", f"列出{s}{noun}最多的前{n}個{label}"]), group(col, alias, cond, *conds, top=n)


CONTENT = ["貓", "小孩", "海", "日出", "花", "煙火", "車子", "雪", "彩虹", "蛋糕", "飛機", "廟", "瀑布", "櫻花", "夜景", "星空"]
PEOPLE = ["爸爸", "阿嬤", "女兒", "同事", "我老婆", "小華", "我自己"]
CAMERA = ["光圈 f2.8", "ISO 超過 1600", "快門 1/500 秒", "焦距 50mm", "用閃光燈", "用 Sony 相機", "用 iPhone 15", "用超廣角鏡頭", "長曝光"]
OTHER = [
    "哪些照片是黑白的", "照片總共占多少空間", "解析度最高的是哪張照片", "有幾張照片是直的", "最模糊的照片有哪些", "哪張照片被按過愛心",
    "我把哪些照片分享給朋友", "超過一分鐘的影片有幾支", "影片總長度加起來多久", "有聲音的影片有哪些", "下雨天拍的照片有幾張",
    "拍照那天的氣溫是幾度", "重複的照片有幾張", "哪些照片修過圖", "照片裡的文字寫什麼", "4K 影片有幾支", "這趟旅行花了多少錢",
    "檔案小於 1MB 的照片有幾張", "哪幾張自拍最好看", "截圖有幾張", "慢動作影片有哪些", "照片裡總共出現幾個人", "全景照片有幾張",
    "推薦一張適合當桌布的照片", "哪些照片在室內拍的",
]


def q_unsupported():
    r = rng.random()
    pre = pick(["", "", pick(["去年", "上個月", "2023年", "今年"]), f"在{pick(PLACES)}拍的照片，"])
    if r < 0.35:
        c = pick(CONTENT)
        q = pick([f"{pre}有{c}的有哪些", f"{pre}拍到{c}的有幾張", f"列出畫面裡有{c}的照片", f"幾支影片裡面看得到{c}"])
    elif r < 0.55:
        c = pick(PEOPLE)
        q = pick([f"{pre}有{c}的是哪幾張", f"{c}出現在幾張照片裡", f"找跟{c}一起拍的照片"])
    elif r < 0.7:
        q = pick([f"{pre}{pick(CAMERA)}拍的有幾張", f"列出{pick(CAMERA)}拍的照片"])
    else:
        q = pick(OTHER)
    return q, "SELECT 'UNSUPPORTED';"


# ---------- v2 補的題目 ----------
def around(t, tc):
    """把時間放進句子，有時再加上地點。"""
    noun, unit, verb, cond = media()
    p, pc = place() if rng.random() < 0.35 else ("", None)
    at = f"在{p}" if p else ""
    return pick([
        f"{t}{at}{verb}了幾{unit}{noun}", f"{t}{at}{verb}的{noun}有多少{unit}", f"{at or '我'}{verb}的{noun}裡，{t}{verb}的有幾{unit}",
        f"{t}{at}總共有幾{unit}{noun}", f"算一下{t}{at}{verb}的{noun}數量",
    ]), count(cond, pc, tc)


def q_before_after():
    y = rng.randint(2016, 2025)
    if rng.random() < 0.6:
        t = pick([f"{y}年以前，{y}年不算，", f"{y}年以前（不含{y}年）", f"比{y}年還早的時候", f"還沒到{y}年之前", f"{y}年之前，不包括{y}年，"])
        return around(t, f"{YEAR} < '{y}'")
    t = pick([f"從{y}年開始", f"{y}年起到現在", f"{y}年以後，包含{y}年，", f"自從{y}年以來"])
    return around(t, f"{YEAR} >= '{y}'")


def q_weekend():
    if rng.random() < 0.6:
        return around(pick(["週六日", "六日", "星期六和星期天", "週末兩天", "禮拜六日", "週末"]), "strftime('%w', taken_at) IN ('0', '6')")
    return around(pick(["平日", "週一到週五", "星期一到星期五", "上班日（週一到週五）"]), "strftime('%w', taken_at) BETWEEN '1' AND '5'")


def q_two_periods():
    kind = rng.randrange(5)
    if kind == 0:
        a, b = rng.sample(range(2015, 2026), 2)
        words, col, terms = [f"{a}年", f"{b}年"], YEAR, [f"'{a}'", f"'{b}'"]
    else:
        options, col = pick([
            ([("今年", THIS_YEAR), ("去年", last_year(1)), ("前年", last_year(2)), ("大前年", last_year(3))], YEAR),
            ([("今年", THIS_YEAR), ("去年", last_year(1)), ("前年", last_year(2))], YEAR),
            ([("這個月", "strftime('%Y-%m', 'now', 'localtime')"), ("上個月", "strftime('%Y-%m', 'now', 'localtime', 'start of month', '-1 month')"),
              ("上上個月", "strftime('%Y-%m', 'now', 'localtime', 'start of month', '-2 month')")], MONTH),
            ([("今天", "date('now', 'localtime')"), ("昨天", "date('now', 'localtime', '-1 day')"), ("前天", "date('now', 'localtime', '-2 day')")], DAY),
        ])
        chosen = rng.sample(options, 2)
        words, terms = [w for w, _ in chosen], [s for _, s in chosen]
    joined = pick([f"{words[0]}{j}{words[1]}" for j in ("和", "跟", "加上", "還有")])
    noun, unit, verb, cond = media()
    p, pc = place() if rng.random() < 0.35 else ("", None)
    at = f"在{p}" if p else ""
    return pick([
        f"{joined}{at}一起算，{verb}了幾{unit}{noun}", f"{joined}{at}的{noun}合起來多少{unit}", f"{joined}這兩段時間{at}{verb}了幾{unit}{noun}",
        f"{noun}{at}，{joined}總共幾{unit}", f"把{joined}{at}{verb}的{noun}加總，有幾{unit}",
    ]), count(cond, pc, f"{col} IN ({', '.join(terms)})")


def q_order():
    noun, unit, verb, cond = media()
    p, pc = place()
    t, tc = any_time()
    label, conds = pick([(f"{t}在{p}{verb}的", (pc, tc)), (f"{t}{verb}的", (tc,)), (f"在{p}{verb}的", (pc,)), (f"{t}沒有地點的", ("latitude IS NULL", tc))])
    desc = rng.random() < 0.7
    how = pick(["從新到舊", "由新到舊", "從最新的開始", "倒過來從最近的", "日期新的先"] if desc else ["從舊到新", "由舊到新", "從最早的開始", "日期舊的先"])
    return pick([
        f"{label}{noun}{how}列給我", f"{how}列出{label}{noun}", f"{label}{noun}，{how}排", f"我要看{label}{noun}，請{how}排列", f"把{label}{noun}{how}排好",
    ]), listing(cond, *conds, desc=desc)


def q_file_info():
    noun, unit, _, _ = media()
    size = pick(["2MB", "5MB", "20MB", "100MB", "1GB"])
    return pick([
        f"檔案最小的{noun}是哪{unit}", f"{noun}檔案由大到小排", f"大小超過 {size} 的{noun}", f"所有{noun}加起來有幾 GB", f"{noun}用掉多少硬碟容量",
        f"哪{unit}{noun}的檔案特別大", f"{noun}的畫素是多少", f"解析度超過 4000 的{noun}有幾{unit}", f"{noun}寬度和高度各是多少", 
        "影片平均多長", "三十秒以內的影片有幾支", "時間最長的五支影片", "影片的幀率是多少", f"{noun}的檔案大小",
    ]), "SELECT 'UNSUPPORTED';"


# ---------- v3 補的題目 ----------
def load_spots():
    """官方景點名稱，扣掉 test3.jsonl 考的那些（包含名稱互相包含的）。"""
    exam = {re.search(r"region LIKE '%(.*?)%'", t["sql"])[1] for t in map(json.loads, open(HERE / "test3.jsonl", encoding="utf-8")) if t.get("place")}
    exam |= {t["place"][5] for t in map(json.loads, open(HERE / "test3.jsonl", encoding="utf-8")) if t.get("place")}
    with open(HERE / "attractions.csv", encoding="utf-8-sig", newline="") as f:
        names = [r["name"] for r in csv.DictReader(f)]
    return [n for n in names if re.fullmatch(r"[A-Za-z0-9\u4e00-\u9fff ]{2,11}", n) and not any(e in n or n in e for e in exam)]


SPOT_NAMES = load_spots()
TAIL = re.compile(r"(國家森林遊樂區|森林遊樂區|國家風景區|風景區|藝術特區|文化創意園區|文創園區|文化園區|觀光工廠|休閒農場|生態農場|登山步道|自然步道|親水公園|紀念館|遊憩區|園區)$")


def spot():
    """回傳 (問句裡的名稱, 條件)。有時只說簡稱，SQL 就用簡稱當關鍵字。"""
    n = pick(SPOT_NAMES)
    short_name = TAIL.sub("", n)
    if short_name != n and len(short_name) >= 2 and rng.random() < 0.4:
        n = short_name
    shown = n.replace("台", "臺") if "台" in n and rng.random() < 0.2 else n
    return shown, like(n)


def q_spot():
    noun, unit, verb, cond = media()
    s, sc = spot()
    r = rng.random()
    if r < 0.5:
        return pick([
            f"在{s}{verb}了幾{unit}{noun}", f"{s}有幾{unit}{noun}", f"{s}{verb}過多少{noun}", f"{s}的{noun}總共幾{unit}", f"去{s}{verb}了幾{unit}{noun}",
            f"{noun}是在{s}{verb}的有幾{unit}", f"{s}{noun}數", f"我到{s}{verb}了多少{unit}{noun}", f"{s}總共{verb}了幾{unit}",
        ]), count(cond, sc)
    if r < 0.7:
        t, tc = any_time()
        return pick([
            f"{t}在{s}{verb}了幾{unit}{noun}", f"{s}{t}的{noun}有幾{unit}", f"{t}去{s}{verb}了多少{noun}", f"{t}{s}{noun}有多少{unit}",
        ]), count(cond, sc, tc)
    if r < 0.88:
        order = rng.random()
        if order < 0.25:
            return pick([f"{s}的{noun}從新到舊列出來", f"列出在{s}{verb}的{noun}，新的在前"]), listing(cond, sc, desc=True)
        return pick([f"列出{s}的{noun}", f"在{s}{verb}的{noun}有哪些", f"我想看{s}的{noun}", f"{s}{noun}清單", f"找出去{s}{verb}的{noun}"]), listing(cond, sc)
    if rng.random() < 0.5:
        return pick([f"{s}最早的一{unit}{noun}", f"第一次在{s}{verb}的{noun}是哪{unit}"]), listing(cond, sc, limit=1)
    return pick([f"{s}最新的一{unit}{noun}", f"最後一次在{s}{verb}的{noun}是哪{unit}"]), listing(cond, sc, desc=True, limit=1)


THINGS = {
    "廟": ["石獅子", "香爐", "屋頂的龍"], "老街": ["招牌", "小吃攤", "紅磚牆"], "博物館": ["雕像", "古董車", "化石標本"], "公園": ["溜滑梯", "鴿子", "噴水池"],
    "夜市": ["臭豆腐", "人潮", "射氣球攤位"], "農場": ["乳牛", "兔子", "向日葵"], "步道": ["蝴蝶", "吊橋", "蛇"], "海邊": ["螃蟹", "帆船", "沙雕"],
    "車站": ["火車頭", "月台時鐘"], "工廠": ["機器", "包裝線"], "圖書館": ["書架", "閱讀的人"],
}


def q_spot_contrast():
    """有場所的詞，但問的是畫面內容，還是要說查不到。"""
    place_word = pick(list(THINGS))
    thing = pick(THINGS[place_word])
    return pick([
        f"{place_word}裡拍到{thing}的照片有幾張", f"畫面裡有{thing}的{place_word}照片", f"照片看得到{thing}的有哪些", f"哪些照片拍到{place_word}的{thing}",
        f"有{thing}的影片有幾支", f"照片裡出現{place_word}{thing}的是哪幾張", f"跟{pick(PEOPLE)}在{place_word}合照的有幾張",
    ]), "SELECT 'UNSUPPORTED';"


# ---------- v4 補的題目 ----------
def year_or_month():
    """固定年份、今年去年前年，或這個月上個月。"""
    y = rng.randint(2015, 2025)
    return pick([
        (f"{y}年", f"{YEAR} = '{y}'"), ("今年", f"{YEAR} = {THIS_YEAR}"), ("去年", f"{YEAR} = {last_year(1)}"), ("前年", f"{YEAR} = {last_year(2)}"),
        ("這個月", f"{MONTH} = strftime('%Y-%m', 'now', 'localtime')"), ("上個月", f"{MONTH} = strftime('%Y-%m', 'now', 'localtime', 'start of month', '-1 month')"),
    ])


def ask(t, noun, unit, verb, cond, conds, list_rate=0.15):
    """把條件組成計數題，或少量列表題。t 是問句裡的時間和地點。"""
    if rng.random() < list_rate:
        return pick([f"列出{t}{verb}的{noun}", f"{t}{verb}的{noun}有哪些", f"我想看{t}{verb}的{noun}"]), listing(cond, *conds)
    return pick([
        f"{t}{verb}了幾{unit}{noun}", f"{t}{verb}的{noun}有幾{unit}", f"{t}{noun}有多少{unit}", f"{t}總共{verb}了多少{noun}", f"{t}{verb}的{noun}加起來幾{unit}",
        f"算一下{t}{verb}的{noun}數量",
    ]), count(cond, *conds)


def q_weekday():
    noun, unit, verb, cond = media()
    r = rng.random()
    if r < 0.6:
        d = rng.randrange(7)
        w = pick(["星期", "禮拜", "週"]) + (pick(["日", "天"]) if d == 0 else "日一二三四五六"[d])
        w, wc = w.replace("週天", "週日"), f"strftime('%w', taken_at) = '{d}'"
    elif r < 0.85:
        w, wc = pick(["六日", "六日", "週末", "週末", "週六週日", "禮拜六日", "星期六日", "假日（六日）"]), "strftime('%w', taken_at) IN ('0', '6')"
    elif r < 0.93:
        w, wc = pick(["平日", "週一到週五"]), "strftime('%w', taken_at) BETWEEN '1' AND '5'"
    else:
        a, b = sorted(rng.sample(range(7), 2))
        n = pick(["星期", "禮拜"])
        w, wc = f"{n}{'日一二三四五六'[a]}跟{n}{'日一二三四五六'[b]}", f"strftime('%w', taken_at) IN ('{a}', '{b}')"
    r = rng.random()
    if r < 0.35:
        return ask(w, noun, unit, verb, cond, (wc,))
    if r < 0.65:
        t, tc = year_or_month()
        return ask(pick([f"{t}{w}", f"{t}的{w}"]), noun, unit, verb, cond, (tc, wc))
    if r < 0.85:
        p, pc = place()
        return ask(pick([f"{w}在{p}", f"{w}去{p}"]), noun, unit, verb, cond, (pc, wc))
    word, hc = pick([("晚上八點以後", ">= '20'"), ("晚上九點之後", ">= '21'"), ("下午五點以後", ">= '17'"), ("早上八點以前", "< '08'"), ("早上七點前", "< '07'")])
    return ask(w + word, noun, unit, verb, cond, (wc, f"strftime('%H', taken_at) {hc}"))


HOLIDAYS = [("元旦", 1, 1), ("情人節", 2, 14), ("婦女節", 3, 8), ("兒童節", 4, 4), ("勞動節", 5, 1), ("教師節", 9, 28), ("國慶日", 10, 10), ("萬聖節", 10, 31), ("跨年夜", 12, 31)]


def q_every_year():
    noun, unit, verb, cond = media()
    every = pick(["每年", "每年", "歷年", "每一年的", "不管哪一年的", "這些年的"])
    if rng.random() < 0.4:
        name, m, d = pick(HOLIDAYS)
        t = every + pick([name, f"{name}（{m}月{d}日）", f"{name} {m} 月 {d} 日", f"{m}月{d}日{name}"])
    else:
        m, d = rng.randint(1, 12), rng.randint(1, 28)
        t = every + pick([f"{m}月{d}日", f"{m} 月 {d} 日", f"{m}月{d}號", f"{m}/{d}", f"{CN[m]}月{d}日"])
        if rng.random() < 0.2:
            t = pick([f"結婚紀念日是{m}月{d}日，每年這天", f"{m}月{d}日這天，歷年"])
    return ask(t, noun, unit, verb, cond, (f"strftime('%m-%d', taken_at) = '{m:02d}-{d:02d}'",))


def load_number_names():
    """名稱裡有數字的地名，扣掉 test3、test4 考的。"""
    exam = {t["place"][5] for f in ("test3.jsonl", "test4.jsonl") for t in map(json.loads, open(HERE / f, encoding="utf-8")) if t.get("place")}
    with open(HERE / "attractions.csv", encoding="utf-8-sig", newline="") as f:
        names = [r["name"] for r in csv.DictReader(f)]
    names = [n for n in names if re.fullmatch(r"[\u4e00-\u9fff]{2,6}", n) and re.match(r"[一二三四五六七八九十]", n) and not any(e in n or n in e for e in exam)]
    return names + ["十分", "九份", "三峽", "六龜", "五股", "七堵", "八德", "三義", "四湖", "二水", "七股", "九如", "三芝", "五結", "六腳", "十分", "九份"]


NUMBER_NAMES = load_number_names()


def q_number_place():
    noun, unit, verb, cond = media()
    p = pick(NUMBER_NAMES)
    r = rng.random()
    if r < 0.3:
        return ask(pick([f"在{p}", p, f"去{p}"]), noun, unit, verb, cond, (like(p),))
    if r < 0.8:
        t, tc = year_or_month()
    else:  # 對照：真的在講月份
        word, base = pick([("今年", THIS_YEAR), ("去年", last_year(1)), ("前年", last_year(2))])
        m = rng.randint(1, 10)
        t, tc = f"{word}{CN[m]}月", f"{MONTH} = {base} || '-{m:02d}'"
    return ask(pick([f"{t}在{p}", f"{t}{p}", f"{t}去{p}", f"{p}{t}"]), noun, unit, verb, cond, (like(p), tc))


def q_no_place():
    noun, unit, verb, cond = media()
    t, tc = year_or_month()
    no = pick(["沒有 GPS", "沒有定位", "沒有座標", "沒有位置資料", "缺少地點", "沒有地點"])
    conds = ("latitude IS NULL", tc)
    if rng.random() < 0.5:
        return pick([f"{t}{no}的{noun}有哪些", f"列出{t}{no}的{noun}", f"{t}哪些{noun}{no}", f"我想看{t}{no}的{noun}"]), listing(cond, *conds)
    return pick([f"{t}{no}的{noun}有幾{unit}", f"{t}有多少{noun}{no}", f"{t}{verb}的{noun}，{no}的有幾{unit}"]), count(cond, *conds)


# ---------- v5 補的題目 ----------
def q_total():
    if rng.random() < 0.14:
        return pick([
            "照片跟影片合起來有幾個", "照片和影片的總數", "全部檔案有多少個", "這裡總共存了幾個檔案", "照片影片加在一起多少", "資料庫裡全部有幾筆資料",
            "照片連同影片一共幾個", "檔案總數是多少",
        ]), count()
    noun, unit, verb, cond = media()
    where_ = pick(["手機裡", "手機裡面", "電腦裡", "硬碟裡", "相簿裡", "資料庫裡", "這裡面", "圖庫裡", "資料夾裡"])
    now = pick(["現在", "目前", "到現在", "至今", "一直到今天", "這些年"])
    return pick([
        f"我的{noun}總共有幾{unit}", f"我的{noun}有多少{unit}", f"我的{noun}總數是多少", f"我所有的{noun}有幾{unit}", f"我手上的{noun}有幾{unit}",
        f"{now}總共有幾{unit}{noun}", f"{now}{noun}有幾{unit}", f"{now}我有多少{noun}", f"{now}一共{verb}了多少{noun}", f"我{now}{verb}了幾{unit}{noun}",
        f"{where_}有多少{noun}", f"{where_}一共有幾{unit}{noun}", f"{where_}的{noun}總共幾{unit}", f"{where_}全部{noun}的數量", f"我{where_}有幾{unit}{noun}",
        f"{noun}全部加起來有幾{unit}", f"{noun}到底有多少{unit}", f"總共幾{unit}{noun}", f"我究竟{verb}了幾{unit}{noun}", f"{noun}總量", f"全部{noun}的總數有多少",
    ]), count(cond)


ALL_HOLIDAYS = [
    ("元旦", 1, 1), ("情人節", 2, 14), ("西洋情人節", 2, 14), ("和平紀念日", 2, 28), ("婦女節", 3, 8), ("愚人節", 4, 1), ("兒童節", 4, 4), ("勞動節", 5, 1),
    ("父親節", 8, 8), ("爸爸節", 8, 8), ("教師節", 9, 28), ("國慶日", 10, 10), ("雙十節", 10, 10), ("萬聖節", 10, 31), ("平安夜", 12, 24), ("聖誕夜", 12, 24),
    ("聖誕節", 12, 25), ("耶誕節", 12, 25), ("跨年夜", 12, 31), ("跨年那天", 12, 31),
]


def q_holiday():
    noun, unit, verb, cond = media()
    name, m, d = pick(ALL_HOLIDAYS)
    dc = f"strftime('%m-%d', taken_at) = '{m:02d}-{d:02d}'"
    if rng.random() < 0.65:
        return ask(pick(["每年", "每年", "歷年", "這幾年", "每一年的"]) + name, noun, unit, verb, cond, (dc,), 0.12)
    y = rng.randint(2015, 2025)
    t, tc = pick([(f"{y}年", f"{YEAR} = '{y}'"), ("去年", f"{YEAR} = {last_year(1)}"), ("前年", f"{YEAR} = {last_year(2)}")])
    return ask(t + pick(["", "的"]) + name, noun, unit, verb, cond, (tc, dc), 0.12)


def q_no_answer():
    """農曆或第幾個星期日的節日，每年日期不同，查不到；拍攝工具也查不到。"""
    noun, unit, verb, cond = media()
    if rng.random() < 0.6:
        name = pick(["中秋節", "端午節", "母親節", "除夕", "春節", "農曆過年", "元宵節", "農曆新年", "七夕", "清明節", "感恩節"])
        t = pick(["每年", "歷年", "去年", "今年", "2023年", "前年"])
        q = pick([f"{t}{name}{verb}了幾{unit}{noun}", f"{t}{name}的{noun}有多少{unit}", f"列出{t}{name}的{noun}", f"{t}{name}{verb}的{noun}有哪些"])
    else:
        tool = pick(["平板", "單眼相機", "空拍機", "我的舊手機", "後鏡頭", "蘋果手機", "行車紀錄器"])
        q = pick([f"用{tool}{verb}的{noun}有幾{unit}", f"{tool}{verb}的{noun}有哪些", f"哪些{noun}是用{tool}{verb}的"])
    return q, "SELECT 'UNSUPPORTED';"


def q_year_weekend():
    noun, unit, verb, cond = media()
    t, tc = year_or_month()
    six = rng.random() < 0.7
    w = pick(["六日", "六日", "六日", "週末"]) if six else pick(["平日", "星期六", "週日"])
    wc = {"平日": "strftime('%w', taken_at) BETWEEN '1' AND '5'", "星期六": "strftime('%w', taken_at) = '6'", "週日": "strftime('%w', taken_at) = '0'"}.get(w, "strftime('%w', taken_at) IN ('0', '6')")
    return ask(pick([f"{t}{w}", f"{t}的{w}", f"{w}在{t}"]) if not t.endswith("月") else f"{t}{w}", noun, unit, verb, cond, (tc, wc))


def q_each():
    """每月或每年各多少，加上時間或地點。"""
    noun, unit, verb, cond = media()
    if rng.random() < 0.5:
        y = rng.randint(2015, 2025)
        t, tc = pick([(f"{y}年", f"{YEAR} = '{y}'"), ("今年", f"{YEAR} = {THIS_YEAR}"), ("去年", f"{YEAR} = {last_year(1)}"), ("前年", f"{YEAR} = {last_year(2)}")])
        return pick([f"{t}每個月{verb}幾{unit}{noun}", f"{t}每月{noun}數", f"{t}各個月分別{verb}了多少{noun}", f"{t}每個月的{noun}各幾{unit}"]), group(MONTH, "ym", cond, tc)
    p = pick(["台南", "屏東", "台東", "南投", "台北", "嘉義", "宜蘭", "墾丁", "日月潭", "新北"])
    return pick([f"{p}每年{verb}幾{unit}{noun}", f"{p}每年各{verb}了多少{noun}", f"每年在{p}{verb}了幾{unit}{noun}", f"{p}每一年的{noun}有幾{unit}"]), group(YEAR, "y", cond, like(p))


def q_shifen():
    """「十分」是地名，不是分鐘或十月。"""
    noun, unit, verb, cond = media()
    p = pick(["十分", "十分", "十分老街", "十分瀑布"])
    if rng.random() < 0.6:
        return ask(pick([p, f"在{p}", f"去{p}"]), noun, unit, verb, cond, (like(p),))
    t, tc = year_or_month()
    return ask(pick([f"{t}在{p}", f"{t}去{p}"]), noun, unit, verb, cond, (like(p), tc))


MAKERS = {
    "計數": q_count, "地點": q_place, "固定時間": lambda: q_time(fixed_time), "相對時間": lambda: q_time(relative_time),
    "時間加地點": q_time_place, "列表": q_list, "最早最新": q_extreme, "分組統計": q_group, "哪個最多": q_top, "答不出來": q_unsupported,
    "年份前後": q_before_after, "週末平日": q_weekend, "兩段時間合計": q_two_periods, "排序說法": q_order, "檔案資訊": q_file_info,
    "景點名稱": q_spot, "景點對照": q_spot_contrast,
    "星期幾": q_weekday, "每年某天": q_every_year, "數字地名": q_number_place, "沒有地點": q_no_place,
    "問總數": q_total, "節日": q_holiday, "算不出來": q_no_answer, "年份加週末": q_year_weekend, "每月每年": q_each, "十分": q_shifen,
}


def casual(q):
    """加入口語的開頭和結尾，SQL 不變。"""
    if rng.random() < 0.22:
        if re.match(r"列出|顯示|找|把|算|查|統計|給我", q):  # 命令句
            q = pick(["幫我", "請", "麻煩"]) + q
        elif not q.startswith("我"):
            q = pick(["幫我查", "請問", "我想知道", "欸，", "麻煩查一下", "想問一下，"]) + q
    if rng.random() < 0.3:
        q += pick(["？", "?", "呢", "啊", "呢？"]) if re.search(r"幾|多少|哪|什麼", q) else pick(["。", ""])
    return q


def norm(q):
    q = re.sub(r"幫我查|請問|我想知道|麻煩查一下|想問一下|查一下|^欸|^幫我|^麻煩|^請|[\s，。？?、（）呢啊]", "", q)
    return q.replace("臺", "台")


def similarity(a, b):
    return SequenceMatcher(None, a, b, autojunk=False).ratio()


def main():
    system = (HERE / "system_prompt.txt").read_text(encoding="utf-8").strip()
    test = [json.loads(x) for x in open(HERE / "test.jsonl", encoding="utf-8")]
    test_q = [norm(t["question"]) for t in test]
    test_sql = {t["sql"] for t in test if re.search(r"LIKE|'\d{4}", t["sql"])}
    new = [json.loads(x) for x in open(HERE / "test2.jsonl", encoding="utf-8")]  # 補的題目也要避開新考卷
    newest = [json.loads(x) for x in open(HERE / "test3.jsonl", encoding="utf-8")]
    con = sqlite3.connect(f"file:{(HERE / 'fake.db').as_posix()}?mode=ro", uri=True)

    data, used_sql, rejected = {"valid": [], "train": []}, Counter(), Counter()
    seen = {"valid": [], "train": []}
    for split, i, plan in (("valid", 1, BUDGET), ("train", 0, BUDGET), ("valid", 1, EXTRA), ("train", 0, EXTRA),
                           ("valid", 1, SPOTS), ("train", 0, SPOTS),
                           ("valid", 1, DAYS), ("train", 0, DAYS), ("valid", 1, TOTALS), ("train", 0, TOTALS)):  # 先抽 valid，train 再避開它
        if plan is EXTRA and split == "valid":
            test_q += [norm(t["question"]) for t in new]
            test_sql |= {t["sql"] for t in new if re.search(r"LIKE|'\d{4}", t["sql"])}
        if plan is SPOTS and split == "valid":
            test_q += [norm(t["question"]) for t in newest]
            test_sql |= {t["sql"] for t in newest if t.get("place")}
        if plan is DAYS and split == "valid":
            days = [json.loads(x) for x in open(HERE / "test4.jsonl", encoding="utf-8")]
            test_q += [norm(t["question"]) for t in days]
            # 每年某天的日期也不能和考卷相同
            test_sql |= {t["sql"] for t in days if re.search(r"LIKE|'\d{4}", t["sql"])}
            exam_days = {d for t in test + days for d in re.findall(r"'(\d\d-\d\d)'", t["sql"])}
        if plan is TOTALS and split == "valid":
            totals = [json.loads(x) for x in open(HERE / "test5.jsonl", encoding="utf-8")]
            test_q += [norm(t["question"]) for t in totals]
            test_sql |= {t["sql"] for t in totals if re.search(r"LIKE|'\d{4}", t["sql"])}
        for cat, budget in plan.items():
            made = tries = 0
            while made < budget[i]:
                tries += 1
                if tries > 20000:
                    raise SystemExit(f"{split} 的「{cat}」只湊到 {made} 筆，句型不夠")
                q, sql = MAKERS[cat]()
                q = casual(q)
                key = norm(q)
                if plan is DAYS and exam_days & set(re.findall(r"'(\d\d-\d\d)'", sql)):
                    rejected["日期和考卷相同"] += 1
                elif sql in test_sql:
                    rejected["SQL 與 test 相同"] += 1
                elif cat not in FREE_SQL and "UNSUPPORTED" not in sql and used_sql[sql] >= MAX_SAME_SQL:
                    rejected["同一句 SQL 太多"] += 1
                elif max(similarity(key, t) for t in test_q) >= MAX_SIM_TEST:
                    rejected["問句像 test"] += 1
                elif split == "train" and max(similarity(key, v) for v in seen["valid"]) >= MAX_SIM_VALID:
                    rejected["問句像 valid"] += 1
                elif seen[split] and max(similarity(key, s) for s in seen[split]) >= MAX_SIM_TRAIN:
                    rejected["問句重複"] += 1
                else:
                    con.execute(sql).fetchall()
                    used_sql[sql] += 1
                    seen[split].append(key)
                    data[split].append((cat, q, sql))
                    made += 1
    con.close()

    for split, rows in data.items():
        rng.shuffle(rows)
        with open(HERE / f"{split}.jsonl", "w", encoding="utf-8", newline="\n") as f:
            for cat, q, sql in rows:
                f.write(json.dumps({"category": cat, "messages": [
                    {"role": "system", "content": system}, {"role": "user", "content": q},
                    {"role": "assistant", "content": sql}]}, ensure_ascii=False) + "\n")
        print(f"{split}：{len(rows)} 筆，不同 SQL {len({s for _, _, s in rows})} 句")
    print("淘汰：", dict(rejected))


if __name__ == "__main__":
    main()
