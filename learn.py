"""學習用的小工具。只讀資料，不會改任何檔案。

用法：
  python learn.py data                 隨機看 3 筆訓練資料
  python learn.py find 以前            找訓練資料裡有這個詞的問題
  python learn.py wrong v1             看某次評估答錯的題目
  python learn.py ask "去年拍了幾張"    問模型，看原始輸出和執行結果（假資料庫）
  python learn.py ask "去年拍了幾張" --no-rules    同一題，但不給模型規則
ask 需要模型服務，先執行 start_ui.bat。
"""
import argparse
import json
import random
import sys
import urllib.error

from eval import HERE, RESULTS, ask, extract, load, run


def train_rows():
    for line in open(HERE / "train.jsonl", encoding="utf-8"):
        r = json.loads(line)
        yield r["category"], r["messages"][1]["content"], r["messages"][2]["content"]


def show(rows):
    for category, question, sql in rows:
        print(f"[{category}] {question}\n    {sql}\n")


def data(args):
    show(random.sample(list(train_rows()), 3))


def find(args):
    hits = [r for r in train_rows() if args.word in r[1] or args.word in r[2]]
    show(hits[:10])
    print(f"訓練資料裡有 {len(hits)} 筆含「{args.word}」" + ("，只列前 10 筆" if len(hits) > 10 else ""))


def wrong(args):
    if not (RESULTS / f"{args.name}.json").exists():
        sys.exit("沒有這次評估，可以選：" + "、".join(sorted(p.stem for p in RESULTS.glob("*.json"))))
    rows = [r for r in load(args.name) if r["status"] != "正確"]
    for r in rows[:args.limit]:
        print(f"{r['id']} [{r['category']}] {r['question']}（{r['status']}）")
        print(f"    模型：{r['model_sql']}\n    標準：{r['sql']}\n    結果：{r['error'] or r['got']}，應為 {r['gold']}\n")
    print(f"共答錯 {len(rows)} 題" + (f"，只列前 {args.limit} 題" if len(rows) > args.limit else ""))


def question(args):
    system = "" if args.no_rules else (HERE / "system_prompt.txt").read_text(encoding="utf-8").strip()
    try:
        text, _ = ask(args.url, system, args.question)
    except (urllib.error.URLError, OSError):
        sys.exit("連不到模型服務，請先執行 start_ui.bat")
    print(f"模型輸出：\n{text}\n")
    sql, _ = extract(text)
    rows, error = run(HERE / "fake.db", sql) if sql else (None, "輸出裡沒有 SQL")
    print(f"在假資料庫的執行結果：{error or rows[:5]}")


ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
sub = ap.add_subparsers(required=True, metavar="指令")
sub.add_parser("data").set_defaults(run=data)
p = sub.add_parser("find")
p.add_argument("word")
p.set_defaults(run=find)
p = sub.add_parser("wrong")
p.add_argument("name")
p.add_argument("--limit", type=int, default=10)
p.set_defaults(run=wrong)
p = sub.add_parser("ask")
p.add_argument("question")
p.add_argument("--no-rules", action="store_true")
p.add_argument("--url", default="http://127.0.0.1:8000")
p.set_defaults(run=question)
args = ap.parse_args()
args.run(args)
