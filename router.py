"""分類器先答：看得懂的常見問題直接套 SQL 模板，其他回傳 None，交給 2B 模型。

分工：分類器（classifier.json）只判斷句型，時間、地點、照片或影片由下面的規則抽取。
符合任一項就回傳 None：
- 分類器判斷是「轉交」，或信心低於門檻
- 問句裡有沒對應到的字，例如「東瀛」
- 抽到的條件和句型對不上，例如有兩個時間

只用 Python 內建套件。classifier.json 由 train_classifier.py 產生。
"""
import csv
import json
import math
import re
from pathlib import Path

HERE = Path(__file__).parent
KINDS = ["計數", "列表", "最早最新", "分組統計", "哪個最多", "轉交"]

YEAR, MONTH, DAY = "strftime('%Y', taken_at)", "strftime('%Y-%m', taken_at)", "date(taken_at)"
# 代表已抽出的詞。用私人使用區的字元，不會和問句裡的字相同
P, T, SEP = "\ue000", "\ue001", "\ue002"

# ---------- 地名 ----------
COUNTY = "台北市 新北市 桃園市 台中市 台南市 高雄市 基隆市 新竹市 新竹縣 苗栗縣 彰化縣 南投縣 雲林縣 嘉義市 嘉義縣 屏東縣 宜蘭縣 花蓮縣 台東縣 澎湖縣 金門縣 連江縣".split()
# 去掉「鄉鎮市區」後是普通名詞或品牌，單獨出現時多半不是在問地名
NOT_PLACE = set("大樹 花壇 水上 大湖 獅子 牡丹 三星 布袋 楊梅 觀音 將軍 高樹 大肚 太平 成功 冬山 竹田 鹽水 海端 春日 安定 寶山 天坑 石兔 城隍廟 孔子廟 文昌宮".split())
TAIL = re.compile(r"(國家森林遊樂區|森林遊樂區|國家風景區|風景區|藝術特區|文化創意園區|文創園區|文化園區|觀光工廠|休閒農場|生態農場|登山步道|自然步道|親水公園|紀念館|遊憩區|園區)$")


def load_places(con):
    """回傳 {地名: 是不是國家}。國外地名只收資料庫裡有的，沒有的就轉交，不回答 0。"""
    names = set(COUNTY) | set((HERE / "towns.txt").read_text(encoding="utf-8").split())
    for file in ("attractions.csv", "landmarks.csv"):
        with open(HERE / file, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                name = r["name"].strip().replace("臺", "台")
                names |= {name} | ({TAIL.sub("", name)} if len(TAIL.sub("", name)) > 2 else set())
    countries = {"台灣"}
    for country, region, city, place in con.execute("SELECT DISTINCT country, region, city, place_name FROM photos"):
        countries |= {country} if country else set()
        names |= {x for x in (region, city) if x} | set((place or "").split("、"))
    names |= {n[:-1] for n in names if len(n) > 2 and n[-1] in "縣市鄉鎮區"}
    places = {n: False for n in names if len(n) > 1 and n not in NOT_PLACE and "'" not in n and "%" not in n and "_" not in n}
    return places | {c: True for c in countries}


def place_sql(name, is_country):
    if is_country:
        return f"country LIKE '%{name}%'"
    return f"(region LIKE '%{name}%' OR city LIKE '%{name}%' OR place_name LIKE '%{name}%')"


# ---------- 時間 ----------
CN = "一二三四五六七八九"
NUM = r"\d+|[一二兩三四五六七八九十]+"
M = r"(1[0-2]|0?[1-9]|十[一二]?|[一二三四五六七八九])月份?"


def number(s):
    if s.isdecimal():
        return int(s)
    s = s.replace("兩", "二")
    if "十" not in s:
        return CN.index(s) + 1 if len(s) == 1 else None
    a, _, b = s.partition("十")
    if len(a) > 1 or len(b) > 1:
        return None
    return (CN.index(a) + 1 if a else 1) * 10 + (CN.index(b) + 1 if b else 0)


def year_ago(n):
    return f"strftime('%Y', 'now', 'localtime', 'start of year', '-{n} year')" if n else "strftime('%Y', 'now', 'localtime')"


AGO = {"今年": 0, "去年": 1, "前年": 2, "大前年": 3}
Y4 = r"(?<!\d)((?:19|20)\d\d)"
TIMES = [
    (Y4 + r"年(1[0-2]|0?[1-9])月(3[01]|[12]\d|0?[1-9])[日號]", lambda m: f"{DAY} = '{m[1]}-{int(m[2]):02d}-{int(m[3]):02d}'"),
    (Y4 + r"([/-])(1[0-2]|0?[1-9])\2(3[01]|[12]\d|0?[1-9])(?!\d)", lambda m: f"{DAY} = '{m[1]}-{int(m[3]):02d}-{int(m[4]):02d}'"),
    (Y4 + "年" + M, lambda m: f"{MONTH} = '{m[1]}-{number(m[2]):02d}'"),
    (Y4 + r"[/-](1[0-2]|0?[1-9])(?![\d/-])", lambda m: f"{MONTH} = '{m[1]}-{int(m[2]):02d}'"),
    (Y4 + r"(?:年(?:一整年|整年)?|那年|那一年|(?![\d年]))", lambda m: f"{YEAR} = '{m[1]}'"),
    ("(大前年|今年|去年|前年)的?" + M, lambda m: f"{MONTH} = {year_ago(AGO[m[1]])} || '-{number(m[2]):02d}'"),
    ("(?:自從|從)?(大前年|去年|前年)(?:開始|起)?(?:一直)?(?:以來|到現在|到目前為止|到目前|至今(?!年))", lambda m: f"{YEAR} >= {year_ago(AGO[m[1]])}"),
    ("(大前年|今年|去年|前年)(?:一整年|整年|以來|到現在|到目前為止|到目前|至今)?", lambda m: f"{YEAR} = {year_ago(AGO[m[1]])}"),
    ("上上個?月", lambda m: f"{MONTH} = strftime('%Y-%m', 'now', 'localtime', 'start of month', '-2 month')"),
    ("上個?月", lambda m: f"{MONTH} = strftime('%Y-%m', 'now', 'localtime', 'start of month', '-1 month')"),
    ("(?:這個月|本月)(?:到現在|到目前為止|以來)?", lambda m: f"{MONTH} = strftime('%Y-%m', 'now', 'localtime')"),
    ("大前天", lambda m: f"{DAY} = date('now', 'localtime', '-3 day')"),
    ("前天", lambda m: f"{DAY} = date('now', 'localtime', '-2 day')"),
    ("昨天|昨日", lambda m: f"{DAY} = date('now', 'localtime', '-1 day')"),
    ("今天|今日", lambda m: f"{DAY} = date('now', 'localtime')"),
    (rf"(?:最近|近|過去)({NUM})天", lambda m: number(m[1]) and f"{DAY} > date('now', 'localtime', '-{number(m[1])} day')"),
]

# ---------- 其他條件 ----------
GPS = r"(?:GPS|gps|定位資訊|定位|座標|位置資料|位置資訊|地點資訊|地點資料|地點|位置)"
GPS_NO = rf"(?:沒有|沒|無|缺少)(?:記錄到?|標記?)?{GPS}"
GPS_YES = rf"(?:帶有|有)(?:記錄到?|標記?)?{GPS}(?:的紀錄|的記錄)?"
DIMS = {"年": (YEAR, "y"), "月": (MONTH, "ym"), "天": (DAY, "d"), "縣市": ("region", None), "鄉鎮": ("city", None), "國家": ("country", None)}
UNIT_WORD = {"年": "年度|年份|年", "月": "月份|月", "縣市": "縣市|城市", "鄉鎮": "鄉鎮市區|鄉鎮區|鄉鎮|區", "國家": "國家|國"}
EACH = [(d, rf"(?:每一個|每個|每一|每|各個|各|不同)(?:{w})|(?:依照|依|按照|按)(?:{w})(?:分開列|分開|分組|統計|分)") for d, w in UNIT_WORD.items()]
WHICH = [(d, rf"哪一?個?(?:{w})") for d, w in {**UNIT_WORD, "天": "天|日"}.items()]
WHICH_N = [(d, rf"(?:{w})") for d, w in {**UNIT_WORD, "天": "日子|天"}.items()]
SORT_DESC = r"(?:請?(?:按|照|依)?(?:時間|日期)?(?:從|由)新到舊|(?:時間|日期)?(?:從|由)近到遠|(?:最新|新)的(?:排|放)?(?:在)?(?:最)?前面?|從最新的?開始|日期新的先)"
SORT_ASC = r"(?:請?(?:按|照|依)?(?:拍攝)?(?:時間|日期)?(?:(?:從|由)舊到新|(?:從|由)早到晚)|(?:最舊|舊|最早)的(?:排|放)?(?:在)?(?:最)?前面?|從最早的?開始|日期舊的先|(?:按|照|依)(?:時間|日期)(?:先後|順序))"
FIRST, LAST = r"最早|最舊", r"最新|最近|最後"
SINGLE = r"(?:是)?(?:哪一?|那一?|一)[張支部次個]|什麼時候"

# 不影響答案的字。沒列在這裡、也沒被前面抽走的字，就算沒對應到
FILLER = [
    "麻煩查一下", "想問一下", "查一下", "算一下", "我想知道", "我想看", "我要看", "給我看", "列給我", "幫我", "給我", "請問", "麻煩", "請", "欸",
    "都找出來", "找出來", "列出來", "找出", "列出", "列一下", "顯示", "統計", "清單", "有哪些", "是哪些", "哪些", "排列", "排好", "排序", "排",
    "手機裡面", "手機裡", "電腦裡", "硬碟裡", "相簿裡", "資料庫裡面", "資料庫裡", "圖庫裡", "資料夾裡", "這裡面", "這裡",
    "全部加起來", "加起來", "全部", "所有", "總共", "一共", "總數", "總量", "數量", "張數", "張總數", "分別", "到底", "究竟", "那邊", "這邊", "裡面",
    "是多少", "有多少", "多少", "是幾", "幾", "數", "拍攝", "拍照", "拍", "錄", "過", "了", "的", "在", "去", "到", "於", "我", "有", "是", "把", "找", "查", "算", "看", "列", "共", "各", "裡",
    "張", "支", "部", "個", "嗎", "呢", "啊", "呀", "吧",
]
FILLER = re.compile("|".join(sorted(map(re.escape, FILLER), key=len, reverse=True)))
UNTIL_NOW = re.compile("到目前為止|到現在為止|到現在|目前|至今|現在")
ABOUT_ME = re.compile("(?:有|拍到?|錄到?)我(?!拍|錄|在|去|到|的[照影])|有我的[照影]")  # 問的是畫面裡的人


def clean(question):
    return re.sub(r"[\s，。？?、！!,：:（）()「」]", "", question.replace("臺", "台"))


class Router:
    def __init__(self, con, model=HERE / "classifier.json", threshold=None):
        self.places = load_places(con)
        self.place_re = re.compile("|".join(sorted(map(re.escape, self.places), key=len, reverse=True)))
        m = json.loads(Path(model).read_text(encoding="utf-8"))
        self.weights, self.bias = m["weights"], m["bias"]
        self.threshold = m["threshold"] if threshold is None else threshold

    def mask(self, question):
        """抽出地點和時間，回傳 (換成代號的問句, 地點條件, 時間條件)。"""
        text, places, times = clean(question), [], []
        # 頓號在 clean 時拿掉了，連在一起的兩個地名會轉交
        text = self.place_re.sub(lambda m: places.append(place_sql(m[0], self.places[m[0]])) or P, text)
        for pattern, make in TIMES:
            text = re.sub(pattern, lambda m: times.append(make(m)) or T, text)
        return text, places, times

    def classify(self, masked):
        """回傳 (句型, 信心 0 到 1)。"""
        scores = list(self.bias)
        found = [self.weights[g] for g in grams(masked) if g in self.weights]
        for w in found:
            for i, x in enumerate(w):
                scores[i] += x
        top = max(scores)
        probs = [math.exp(s - top) for s in scores]
        best = probs.index(max(probs))
        return KINDS[best], probs[best] / sum(probs)

    def explain(self, question):
        """回傳 {"sql": SQL 或 None, "kind", "confidence", "why": 轉交的原因}。"""
        masked, places, times = self.mask(question)
        kind, confidence = self.classify(masked)
        out = {"sql": None, "kind": kind, "confidence": round(confidence, 3)}
        if kind == "轉交":
            return {**out, "why": "分類器判斷要轉交"}
        if confidence < self.threshold:
            return {**out, "why": f"信心 {confidence:.2f} 低於 {self.threshold}"}
        sql, why = fill(kind, masked, places, times)
        return {**out, "sql": sql, "why": why}


def grams(text):
    text = f"^{text}$"
    return {text[i:i + n] for n in (1, 2, 3) for i in range(len(text) - n + 1)}


def fill(kind, text, places, times):
    """依句型組出 SQL，回傳 (SQL, None) 或 (None, 轉交的原因)。"""
    def take(pattern):
        nonlocal text
        hits = [m for m in re.finditer(pattern, text)]
        text = re.sub(pattern, SEP, text)
        return hits

    if ABOUT_ME.search(text):
        return None, "問的可能是畫面裡的人"
    if None in times or len(times) > 1:
        return None, "時間不只一個或看不懂"
    if len(places) == 2 and re.search(f"{P}(?:和|跟|或|與){P}", text):
        text, places = re.sub(f"{P}(?:和|跟|或|與){P}", P, text), [f"({places[0]} OR {places[1]})"]
    if len(places) > 1:
        return None, "地點不只一個"
    if f"到{T}" in text:
        return None, "時間是範圍"
    if take(UNTIL_NOW.pattern) and times:
        return None, "時間是範圍"

    no_gps, has_gps = bool(take(GPS_NO)), bool(take(GPS_YES))
    if no_gps and places:
        return None, "地點條件互相矛盾"
    photo, video = bool(take("照片|相片")), bool(take("影片"))
    if photo and video:
        return None, "同時問照片和影片"
    if not photo and not video:
        photo, video = "張" in text, bool(re.search("[支部]", text))
        if photo == video:
            return None, "不知道問照片還是影片"

    each = [d for d, p in EACH if take(p)]
    top = bool(re.search(rf"最多|數量最高|前(?:{NUM})名", text))
    take("數量最多|數量最高|最多")
    limit, dims, single = None, [], False
    if top:
        for m in take(rf"前({NUM})名的?|前?({NUM})個(?={'|'.join(w for _, w in WHICH_N)})"):
            limit = number(m[1] or m[2]) if limit is None else -1
        dims = [d for d, p in (WHICH if limit is None else WHICH + WHICH_N) if take(p)]
    desc, asc = bool(take(SORT_DESC)), bool(take(SORT_ASC))
    first, last = bool(take(FIRST)), bool(take(LAST))
    if take("第一[張支部次個]"):
        first = single = True
    single = bool(take(SINGLE)) or single
    amount = [number(m[1]) for m in take(rf"({NUM})[張支部]")]

    rest = FILLER.sub("", re.sub(f"[{P}{T}{SEP}]", "\n", text)).replace("\n", "")
    if rest:
        return None, f"沒對應到「{rest}」"

    conds = [f"is_video = {int(video)}", *places, "latitude IS NULL" if no_gps else "", "latitude IS NOT NULL" if has_gps else "", *times]
    conds = [c for c in conds if c]
    ranked = first or last or bool(amount)
    if kind == "計數":
        if each or top or desc or asc or ranked or single:
            return None, "條件和句型對不上"
        return f"SELECT COUNT(*) FROM photos WHERE {' AND '.join(conds)};", None
    if kind == "列表":
        if each or top or ranked or single or (desc and asc):
            return None, "條件和句型對不上"
        return listing(conds, desc), None
    if kind == "最早最新":
        if each or top or desc or asc or first == last or len(amount) > 1 or None in amount:
            return None, "條件和句型對不上"
        if not amount and not single:
            return None, "不知道要幾張"
        return listing(conds, last, amount[0] if amount else 1), None
    dims = each if kind == "分組統計" else dims
    if len(dims) != 1 or top != (kind == "哪個最多") or (top and each) or desc or asc or ranked or limit == -1:
        return None, "條件和句型對不上"
    col, alias = DIMS[dims[0]]
    if not alias:
        conds.append(f"{col} IS NOT NULL")
    order = f"n DESC LIMIT {limit or 1}" if top else alias or col
    return f"SELECT {f'{col} AS {alias}' if alias else col}, COUNT(*) AS n FROM photos WHERE {' AND '.join(conds)} GROUP BY {alias or col} ORDER BY {order};", None


def listing(conds, desc, limit=None):
    return (f"SELECT filename, taken_at FROM photos WHERE {' AND '.join(conds)} ORDER BY taken_at"
            f"{' DESC' if desc else ''}{f' LIMIT {limit}' if limit else ''};")
