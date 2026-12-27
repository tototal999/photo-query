"""用考卷（預設 test.jsonl）評估模型，結果存到 results/<名稱>.json。

用法：
  python eval.py baseline                      評估 http://127.0.0.1:8000 上的模型
  python eval.py baseline --limit 3            只試前 3 題
  python eval.py v2_新考卷 --test test2.jsonl   換一份考卷
  python eval.py --compare baseline v1         並排比較兩次結果（要用同一份考卷）

評分：模型的 SQL 和標準 SQL 在唯讀的假資料庫執行，結果相同就算正確。
模型若把 SQL 包在 markdown 或說明文字裡，會取出 SQL 照常評分，另外記錄「夾帶說明文字」。
"""
import argparse
import json
import math
import re
import sqlite3
import sys
import time
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from check_test import check
from fake_db import build, extra_places

HERE = Path(__file__).parent
RESULTS = HERE / "results"
REFUSE = [("UNSUPPORTED",)]


def ask(url, system, question):
    body = {"model": "local", "temperature": 0, "max_tokens": 300,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": question}],
            "chat_template_kwargs": {"enable_thinking": False}}
    req = urllib.request.Request(f"{url}/v1/chat/completions", json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as r:
        choice = json.load(r)["choices"][0]
    return choice["message"]["content"], choice["finish_reason"]


def extract(text):
    """回傳 (SQL 或 None, 是否夾帶其他文字)。"""
    text = re.sub(r"^\s*<think>.*?</think>", "", text, flags=re.S).strip()
    fence = re.search(r"```(?:\w+)?\s*(.*?)(?:```|$)", text, re.S)
    body = fence[1] if fence else text
    m = re.search(r"\b(?:SELECT|WITH)\b[^;]*;?", body, re.S | re.I)
    if not m:
        return None, True
    sql = m[0].strip()
    return sql, text != sql


def run(db, sql):
    """唯讀執行，超過 5 秒就中斷。回傳 (結果, 錯誤)。"""
    con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    end = time.monotonic() + 5
    con.set_progress_handler(lambda: time.monotonic() > end, 10000)
    try:
        return con.execute(sql).fetchall(), None
    except (sqlite3.Error, sqlite3.Warning) as e:
        return None, str(e)
    finally:
        con.close()


def same(got, gold, ordered):
    return got == gold if ordered else Counter(got) == Counter(gold)


def grade(db, test, text):
    gold, err = run(db, test["sql"])
    assert err is None, (test["id"], err)
    sql, extra = extract(text)
    got, error = run(db, sql) if sql else (None, "沒有 SQL")
    if error:
        status = "無法執行"
    elif same(got, gold, test["ordered"]):
        status = "正確"
    elif gold == REFUSE:
        status = "漏拒"
    elif got == REFUSE:
        status = "誤拒"
    else:
        status = "結果錯誤"
    return {"status": status, "extra_text": extra, "model_sql": sql, "error": error,
            "got": repr(got)[:200] if got is not None else None, "gold": repr(gold)[:200]}


def interval(k, n, z=1.96):
    p, d = k / n, 1 + z * z / n
    mid, half = (p + z * z / 2 / n) / d, z * math.sqrt(p * (1 - p) / n + z * z / 4 / n / n) / d
    return mid - half, mid + half


def summary(name, rows):
    n, c = len(rows), Counter(r["status"] for r in rows)
    lo, hi = interval(c["正確"], n)
    print(f"\n[{name}] 正確 {c['正確']}/{n}（95% 信賴區間 {lo:.0%} 到 {hi:.0%}）")
    print(f"可執行 {n - c['無法執行']}/{n}，夾帶說明文字 {sum(r['extra_text'] for r in rows)}")
    print("錯誤：", "，".join(f"{k} {v}" for k, v in c.most_common() if k != "正確") or "無")


def by_category(rows):
    t = defaultdict(lambda: [0, 0])
    for r in rows:
        t[r["category"]][0] += r["status"] == "正確"
        t[r["category"]][1] += 1
    return t


def load(name):
    return json.loads((RESULTS / f"{name}.json").read_text(encoding="utf-8"))["rows"]


def compare(a, b):
    ra, rb = load(a), load(b)
    if [r["id"] for r in ra] != [r["id"] for r in rb]:
        sys.exit("這兩次考的不是同一份考卷，不能比較")
    summary(a, ra)
    summary(b, rb)
    ta, tb = by_category(ra), by_category(rb)
    print(f"\n類別：{a} → {b}")
    for k in ta:
        print(f"  {k}：{ta[k][0]}/{ta[k][1]} → {tb[k][0]}/{tb[k][1]}")
    old = {r["id"]: r["status"] for r in ra}
    for title, want in (("變對", True), ("變錯", False)):
        ids = [r for r in rb if (r["status"] == "正確") == want and (old.get(r["id"]) == "正確") != want]
        print(f"{title} {len(ids)} 題")
        if not want:
            for r in ids:
                print(f"  {r['id']} {r['question']} => {r['model_sql']}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("name", nargs="?")
    ap.add_argument("--url", default="http://127.0.0.1:8000")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--test", default="test.jsonl")
    ap.add_argument("--compare", nargs=2)
    args = ap.parse_args()
    if args.compare:
        return compare(*args.compare)
    if not args.name:
        ap.error("要給這次評估的名稱")

    tests = [json.loads(x) for x in open(HERE / args.test, encoding="utf-8")]
    system = (HERE / "system_prompt.txt").read_text(encoding="utf-8").strip()
    db = HERE / "fake.db"
    build(db, extra=extra_places(tests))
    bad, _ = check(db, tests)
    if bad:
        sys.exit("test 不合格，停止評估：\n" + "\n".join(bad))

    with urllib.request.urlopen(f"{args.url}/v1/models", timeout=30) as r:
        model = json.load(r)["data"][0]["id"]
    print(f"受測模型：{model}")
    rows, start = [], time.time()
    for t in tests[:args.limit]:
        text, finish = ask(args.url, system, t["question"])
        r = {**t, "output": text, "finish": finish, **grade(db, t, text)}
        rows.append(r)
        print(f"{t['id']} {r['status']} {t['question']}", flush=True)
    RESULTS.mkdir(exist_ok=True)
    name = args.name + ("" if args.limit is None else "_試跑")
    (RESULTS / f"{name}.json").write_text(json.dumps(
        {"name": name, "model": model, "test": args.test, "time": f"{datetime.now():%Y-%m-%d %H:%M:%S}", "rows": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
    summary(name, rows)
    for k, (ok, n) in by_category(rows).items():
        print(f"  {k}：{ok}/{n}")
    print(f"共 {time.time() - start:.0f} 秒，存到 results/{name}.json")


if __name__ == "__main__":
    main()
