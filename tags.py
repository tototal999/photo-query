"""照片標籤：匯入時自動貼的規則，和使用者手動貼的標籤。

自動貼的標籤放在 photos.db 的 auto_tags，每次匯入整個重算。
手動貼的、移除的、改過的名稱放在 tags.db，匯入不會重建它，所以不會消失。
畫面上看到的標籤 = 自動貼的（套用改名）扣掉手動移除的，再加上手動貼的。
標籤只用在照片，影片沒有標籤。
"""
import re
import sqlite3
import time
from collections import defaultdict
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path

SCREENSHOT = "截圖"
MAX_LENGTH = 20
RULES = Path(__file__).with_name("標籤設定.txt")

# 1990 到 2050 年的農曆，每年一筆「正月初一的國曆月日:第幾個月後面是閏月（0 是沒有）:每個月是大月（1，30 天）還是小月（0，29 天）」
LUNAR_FIRST = 1990
LUNAR = """
    0127:5:0100100101111 0215:0:010010010111 0204:0:011001001011 0123:3:0110101001010
    0210:0:111010100101 0131:8:0110101100101 0219:0:010110101100 0207:0:101010110110
    0128:5:1001001101101 0216:0:100100101110 0205:0:110010010110 0124:4:1101010010101
    0212:0:110101001010 0201:0:110110100101 0122:2:0101101010101 0209:0:010101101010
    0129:7:1010101011011 0218:0:001001011101 0207:0:100100101101 0126:5:1100100101011
    0214:0:101010010101 0203:0:101101001010 0123:4:1011010101010 0210:0:101011010101
    0131:9:0101010110101 0219:0:010010111010 0208:0:101001011011 0128:6:0101001010111
    0216:0:010100101011 0205:0:101010010011 0125:4:0111010010101 0212:0:011010101010
    0201:0:101011010101 0122:2:0100110110101 0210:0:010010110110 0129:6:1010010101110
    0217:0:101001001110 0206:0:110100100110 0126:5:1110100100110 0213:0:110101010011
    0203:0:010110101010 0123:3:0110101101010 0211:0:100101101101 0131:11:0100101011101
    0219:0:010010101101 0208:0:101001001101 0128:6:1101001001011 0215:0:110100100101
    0204:0:110101010010 0124:5:1101101010100 0212:0:101101011010 0201:0:010101101101
    0122:2:0100101011011 0210:0:010010011011 0130:7:1010010010111 0217:0:101001001011
    0206:0:101010100101 0126:5:1011010100101 0214:0:011011010010 0202:0:101011011010
    0123:3:0101010110110
""".split()


# ---------- 自動貼的規則 ----------
def lunar(day):
    """回傳 (農曆月, 日, 這個月有幾天)。閏月和超出 1990 到 2050 年的回傳 None。"""
    for year in (day.year, day.year - 1):
        if not 0 <= year - LUNAR_FIRST < len(LUNAR):
            continue
        start, leap, big = LUNAR[year - LUNAR_FIRST].split(":")
        left = (day - date(year, int(start[:2]), int(start[2:]))).days
        if left < 0:
            continue
        leap = int(leap)
        for i, b in enumerate(big):
            size = 29 + int(b)
            if left < size:
                if leap and i == leap:
                    return None
                return (i if leap and i > leap else i + 1), left + 1, size
            left -= size
    return None


def split(text):
    """把「#慶生 #家人」拆成標籤名稱。名稱不合規定時丟出 ValueError。"""
    names = list(dict.fromkeys(x for x in re.split(r"[\s#＃、,，]+", text) if x))
    if not names:
        raise ValueError("還沒有輸入標籤")
    for n in names:
        if len(n) > MAX_LENGTH:
            raise ValueError(f"標籤最多 {MAX_LENGTH} 個字：{n}")
        if re.search(r"[。？?！!=]", n):
            raise ValueError(f"標籤不能有標點符號：{n}")
    return names


class Rules:
    """讀標籤設定.txt。寫錯的那一行會指出來，不會默默略過。"""

    def __init__(self, path=RULES):
        self.days, self.folders = [], []
        if not path.exists():
            return
        try:
            lines = path.read_text(encoding="utf-8-sig").splitlines()
        except UnicodeDecodeError:
            raise ValueError(f"{path.name} 不是 UTF-8 編碼，請用記事本另存新檔，編碼選 UTF-8")
        section = None
        for i, line in enumerate(lines, 1):
            line = line.strip()
            if not line or line.startswith("//"):
                continue
            if line in ("[特定日子]", "[資料夾名稱]"):
                section = line
                continue
            left, equal, right = line.rpartition("=")
            left = left.strip()
            try:
                if not section or not equal or not left:
                    raise ValueError("要寫成「3/15 = 慶生」或「資料夾名稱 = 標籤」")
                names = split(right)
                if section == "[資料夾名稱]":
                    self.folders.append((left.casefold(), names))
                else:
                    self.days.append((self.day(left), names))
            except ValueError as e:
                raise ValueError(f"{path.name} 第 {i} 行「{line}」有問題：{e}")

    @staticmethod
    def day(text):
        """回傳 (是不是農曆, 年或 None, 月, 日)。"""
        m = re.fullmatch(r"(農曆)?\s*(?:(\d{4})/)?(\d{1,2})/(\d{1,2})", text)
        if not m:
            raise ValueError("日期要寫成 3/15、2025/10/5 或 農曆 8/15")
        if m[1] and m[2]:
            raise ValueError("農曆不能指定年份，請改寫國曆日期")
        year, month, day = int(m[2]) if m[2] else None, int(m[3]), int(m[4])
        if m[1]:
            if not (1 <= month <= 12 and 1 <= day <= 30):
                raise ValueError("沒有這一天")
        else:
            try:
                date(year or 2024, month, day)  # 2024 是閏年，2/29 也可以
            except ValueError:
                raise ValueError("沒有這一天") from None
        return bool(m[1]), year, month, day

    def tags(self, taken, paths, screenshot):
        """一張照片該自動貼哪些標籤。paths 是同一張照片的所有路徑。"""
        out = {SCREENSHOT} if screenshot else set()
        if taken:
            old = lunar(taken.date())
            for (is_lunar, year, month, day), names in self.days:
                if is_lunar:
                    # 小月沒有三十，寫 30 就算在二十九，例如除夕
                    hit = old and old[0] == month and old[1] == min(day, old[2])
                else:
                    hit = (taken.month, taken.day) == (month, day) and year in (None, taken.year)
                if hit:
                    out.update(names)
        if self.folders:
            parts = {x.casefold() for p in paths for x in p.parts[:-1]}
            for folder, names in self.folders:
                if folder in parts:
                    out.update(names)
        return out


NAMED_SCREENSHOT = re.compile(r"screen[ _-]?shot|screen[ _-]?capture|螢幕截圖|螢幕擷取|屏幕截图|截圖|截屏", re.I)


def is_screenshot(paths, camera, comment):
    """檔名、iPhone 寫在照片裡的註記，或 PNG 又沒有相機資訊。"""
    return (any(NAMED_SCREENSHOT.search(p.stem) for p in paths) or "screenshot" in comment.lower()
            or (paths[0].suffix.lower() == ".png" and not camera))


# ---------- tags.db ----------
@contextmanager
def store(path):
    """開啟 tags.db，沒有就建立。離開時存檔，中途出錯就全部不算。"""
    con = sqlite3.connect(path, timeout=10)
    try:
        with con:
            con.execute("CREATE TABLE IF NOT EXISTS manual (uuid TEXT, tag TEXT, added INTEGER, at REAL, PRIMARY KEY (uuid, tag))")
            # 自動貼的標籤改名後叫什麼。new 是空值代表整個標籤刪除了，不要再貼
            con.execute("CREATE TABLE IF NOT EXISTS renames (old TEXT PRIMARY KEY, new TEXT)")
            yield con
    finally:
        con.close()


def automatic(photos):
    """photos.db 裡自動貼的標籤。舊版程式建的資料庫沒有這張表。"""
    try:
        return photos.execute("SELECT uuid, tag FROM auto_tags").fetchall()
    except sqlite3.OperationalError:
        return []


def load(photos, con):
    """回傳 {照片 uuid: 標籤集合}，只含現在資料庫裡有的照片。"""
    renames, out = dict(con.execute("SELECT old, new FROM renames")), defaultdict(set)
    for uuid, tag in automatic(photos):
        tag = renames.get(tag, tag)
        if tag:
            out[uuid].add(tag)
    manual = con.execute("SELECT uuid, tag, added FROM manual").fetchall()
    if manual:
        known = {u for u, in photos.execute("SELECT uuid FROM photos WHERE is_video = 0")}
        for uuid, tag, added in manual:
            if uuid in known:
                (out[uuid].add if added else out[uuid].discard)(tag)
    return {u: t for u, t in out.items() if t}


def mark(con, pairs, added):
    """pairs 是 [(照片 uuid, 標籤)]，added 是貼上還是移除。"""
    now = time.time()
    con.executemany("INSERT OR REPLACE INTO manual VALUES (?,?,?,?)", [(u, n, int(added), now) for u, n in pairs])


def rename(photos, con, old, new):
    """整個標籤改名。new 已經存在的話就是合併，任一個標籤有的照片都算。"""
    current, now = load(photos, con), time.time()
    touched = defaultdict(int)
    for uuid, added in con.execute("SELECT uuid, added FROM manual WHERE tag IN (?, ?)", (old, new)):
        touched[uuid] |= added
    rows = [(u, new, int(bool(current.get(u, set()) & {old, new}) or added), now) for u, added in touched.items()]
    con.execute("DELETE FROM manual WHERE tag IN (?, ?)", (old, new))
    con.executemany("INSERT INTO manual VALUES (?,?,?,?)", rows)
    redirect(con, old, new)


def delete(con, name):
    con.execute("DELETE FROM manual WHERE tag = ?", (name,))
    redirect(con, name, None)


def redirect(con, old, new):
    """原本自動貼成 old 的，之後改貼 new。"""
    con.execute("UPDATE renames SET new = ? WHERE new = ?", (new, old))
    con.execute("INSERT OR IGNORE INTO renames VALUES (?, ?)", (old, new))
    con.execute("DELETE FROM renames WHERE old = new")


def inherit(con, sources):
    """重複的照片只留一張，把其他張貼過的標籤帶過來。sources 是 {留下的 uuid: 同一張照片的所有 uuid}。

    同一個標籤有貼有移除時，以最後一次的動作為準。
    """
    marks = defaultdict(list)
    for uuid, tag, added, at in con.execute("SELECT uuid, tag, added, at FROM manual"):
        marks[uuid].append((tag, added, at))
    for keep, group in sources.items():
        last = {}
        for tag, added, at in (m for u in group for m in marks.get(u, ())):
            if tag not in last or at > last[tag][1]:
                last[tag] = (added, at)
        con.executemany("INSERT OR REPLACE INTO manual VALUES (?,?,?,?)", [(keep, t, a, at) for t, (a, at) in last.items()])


# ---------- 問句裡的 # ----------
LIST_ALL = re.compile(r"(?:請|幫我|給我|列出|顯示|找出|找|看|所有|全部|有哪些|哪些|的|有|照片|相片|\s|[，,。？?！!])*")


# 標籤後面沒有空格時，接著是這些字才拆開。「#家人們」不拆，會回答沒有這個標籤
ASK_START = re.compile(r"[\d的在到去拍有最哪每各]|[今去前昨]年|大前年|[今昨前]天|昨日|今日|大前天|上上?個?月|這個月|本月|上週|這週|本週|週[一二三四五六日末]|星期|平日|假日"
                       r"|凌晨|早上|上午|中午|下午|傍晚|晚上|半夜|[一二三四五六七八九十]+[月年]|多少|幾|從|自從|近|過去|所有|全部|列出|照片|相片|影片|沒有")
# 句子裡有這些字就是在問問題，不是要列出照片。「最近幾個月」只是時間
ASKS = re.compile(r"多少|哪(?!些$)|什麼|何時|(?<!最近)(?<!過去)幾[個次]")

NOT = r"(?:[-－]|不要)\s*(?=[#＃])"  # 寫在標籤前面，代表排除這個標籤
TAG = re.compile(rf"({NOT})?[#＃]((?:(?!{NOT})[^\s#＃、,，。？?！!])+)")


def parse(question, known, places=None):
    """把「#家人 去年拍了幾張 -#截圖」拆成 (要有的標籤, 要排除的標籤, 剩下的問句)。剩下空字串代表列出全部。

    「#家人去年拍了幾張」沒有空格時，用已經有的標籤去對，取最長的。places 是比對地名的規則，「#家人台南」才拆得開。
    """
    names, without = [], []

    def starts(text):
        return ASK_START.match(text) or (places and places.match(text))

    def take(m):
        word = m[2]
        if word not in known:
            word = max((k for k in known if word.startswith(k) and starts(word[len(k):])), key=len, default=word)
        (without if m[1] else names).append(word)
        return " " + m[2][len(word):]

    rest = TAG.sub(take, question)
    rest = re.sub(r"\s+", " ", re.sub(r"[#＃]", " ", rest)).strip(" 、,，")
    if LIST_ALL.fullmatch(rest):
        rest = ""
    elif not re.search("[張支部]|照片|相片|影片", rest):
        rest = rest.rstrip("。？?！! ")
        if re.search("(?:多少|幾|最[多少高])$", rest):
            rest += "照片"
        elif re.search("最[早晚新舊後].*什麼時候$", rest):
            rest += "的照片"
        elif not ASKS.search(rest):
            rest = f"列出{rest}的照片"
    return list(dict.fromkeys(names)), list(dict.fromkeys(without)), rest
