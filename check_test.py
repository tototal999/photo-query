"""檢查 test.jsonl：每題能執行、答案不是空的或 0、寫錯條件時答案會不同。

用法：
  python check_test.py                  用 fake.db 檢查今天
  python check_test.py 2027-01-01 ...   模擬在指定日期評估
  python check_test.py --test test2.jsonl [日期 ...]   換一份考卷
"""
import json
import re
import sqlite3
import sys
import tempfile
from collections import Counter
from datetime import datetime
from pathlib import Path

from fake_db import PLACES, build, extra_places

HERE = Path(__file__).parent
LANDMARKS = {n for p in PLACES if p[6] for n in p[6].split("、")}


def run(con, sql, day):
    if day:
        sql = sql.replace("'now', 'localtime'", f"'{day}'")
    return con.execute(sql).fetchall()


def conditions(sql):
    """拆出 WHERE 裡最外層的 AND 條件（括號和 BETWEEN 裡的 AND 不拆）。"""
    m = re.search(r" WHERE (.*?)(?= GROUP BY | ORDER BY |;)", sql)
    if not m:
        return None, []
    parts, depth, start, between, text = [], 0, 0, False, m[1]
    for i, ch in enumerate(text):
        depth += (ch == "(") - (ch == ")")
        if depth == 0 and text.startswith(" BETWEEN ", i):
            between = True
        if depth == 0 and text.startswith(" AND ", i):
            if between:
                between = False
            else:
                parts.append(text[start:i])
                start = i + 5
    return m[1], parts + [text[start:]]


def wrong_column(pattern):
    """景點只查縣市鄉鎮，縣市鄉鎮只查景點。"""
    if pattern.strip("'%") in LANDMARKS:
        return f"(region LIKE {pattern} OR city LIKE {pattern})"
    return f"place_name LIKE {pattern}"


def wrong_versions(sql):
    where, parts = conditions(sql)
    for i, p in enumerate(parts):
        if p.endswith("IS NOT NULL") and "region LIKE" in sql:
            continue  # 已限定地點，這個條件多餘
        rest = parts[:i] + parts[i + 1:]
        yield f"漏掉 {p}", sql.replace(f" WHERE {where}", f" WHERE {' AND '.join(rest)}" if rest else "")
    if "is_video = " in sql:
        yield "照片影片相反", re.sub(r"is_video = ([01])", lambda m: f"is_video = {1 - int(m[1])}", sql)
    if "region LIKE" in sql:
        # 地名只存在其中一欄，漏掉那一欄就應該答錯
        yield "地名欄位查錯", re.sub(r"\(region LIKE ('[^']*') OR city LIKE '[^']*' OR place_name LIKE '[^']*'\)",
                               lambda m: wrong_column(m[1]), sql)
    if " DESC" in sql:
        yield "排序相反", sql.replace(" DESC", "")


def check(db, tests, day=None):
    con = sqlite3.connect(f"file:{Path(db).as_posix()}?mode=ro", uri=True)
    bad, same = [], []
    for t in tests:
        try:
            gold = run(con, t["sql"], day)
        except sqlite3.Error as e:
            bad.append(f"{t['id']} 無法執行：{e}")
            continue
        if not gold or gold == [(0,)]:
            bad.append(f"{t['id']} 答案是空的或 0：{t['question']}")
        m = re.search(r"ORDER BY n DESC LIMIT (\d+)", t["sql"])
        if m:
            k = int(m[1])
            more = [r[-1] for r in run(con, t["sql"].replace(m[0], f"ORDER BY n DESC LIMIT {k + 1}"), day)]
            if len(set(more)) < len(more):
                bad.append(f"{t['id']} 名次同分，答案不唯一：{t['question']}")
        for name, sql in wrong_versions(t["sql"]):
            other = run(con, sql, day)
            if (other if t["ordered"] else Counter(other)) == (gold if t["ordered"] else Counter(gold)):
                same.append(f"{t['id']} {name}，答案不變：{t['question']}")
    con.close()
    return bad, same


def main():
    args = sys.argv[1:]
    name = "test.jsonl"
    if args[:1] == ["--test"]:
        name, args = args[1], args[2:]
    tests = [json.loads(line) for line in open(HERE / name, encoding="utf-8")]
    extra = extra_places(tests)
    LANDMARKS.update(p[5] for p in extra)
    questions = [t["question"] for t in tests]
    print(f"{len(tests)} 題，重複問句 {len(questions) - len(set(questions))}")
    failed = False
    jobs = args or [None]
    with tempfile.TemporaryDirectory() as tmp:
        for day in jobs:
            db = HERE / "fake.db"
            if day or extra:
                db = Path(tmp) / "fake.db"
                build(db, datetime.fromisoformat(f"{day} 12:00:00") if day else None, extra)
            bad, same = check(db, tests, day)
            print(f"[{day or '今天'}] 不合格 {len(bad)}，抓不到的錯誤寫法 {len(same)}")
            for line in bad + same:
                print("  ", line)
            failed |= bool(bad)
    sys.exit(failed)


if __name__ == "__main__":
    main()
