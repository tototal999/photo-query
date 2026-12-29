"""比較三組：只用分類器、只用 2B、兩個都用。

用法：
  python eval.py v5_test --test test.jsonl     先讓 2B 答完每份考卷（test2 到 test5 同理，名稱是 v5_test2 等）
  python compare_router.py v5                  再比較，不用重跑模型
  python compare_router.py                     還沒有 2B 成績時，只看分類器
分類器的「查不到」分成兩種：題目本來就查不到（正確），或其實查得到但它不會（無法判斷）。
"""
import json
import sqlite3
import sys
import tempfile
from collections import Counter
from pathlib import Path

from check_test import check
from eval import RESULTS, grade
from fake_db import build, extra_places
from router import Router

HERE = Path(__file__).parent
prefix = sys.argv[1] if len(sys.argv) > 1 else None
total, silent = Counter(), []
print("考卷        題數  分類器回答  其中答錯  只用分類器" + ("  只用 2B  兩個都用" if prefix else ""))
for name in ("test", "test2", "test3", "test4", "test5"):
    tests = [json.loads(x) for x in open(HERE / f"{name}.jsonl", encoding="utf-8")]
    old = {}
    if prefix:
        old = {r["id"]: r for r in json.loads((RESULTS / f"{prefix}_{name}.json").read_text(encoding="utf-8"))["rows"]}
        assert [t["question"] for t in tests] == [r["question"] for r in old.values()], f"{name} 的成績和考卷對不上"
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "fake.db"
        build(db, extra=extra_places(tests))
        bad, _ = check(db, tests)
        if bad:  # 相對日期的題目，某些日子在假資料庫裡剛好沒有照片
            sys.exit("考卷不合格，停止比較：\n" + "\n".join(bad))
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
        router, c = Router(con), Counter(題數=len(tests))
        con.close()
        for t in tests:
            r = router.explain(t["question"])
            mine = r["sql"] and grade(db, t, r["sql"])["status"] == "正確"
            c["回答"] += bool(r["sql"])
            if r["sql"] and not mine:
                c["答錯"] += 1
                silent.append(f"{t['id']} {t['question']}（信心 {r['confidence']}）\n    分類器：{r['sql']}\n    標準：{t['sql']}")
            # 分類器不答時，基本版顯示「無法判斷」，對本來就查不到的題目是正確的
            c["分類器"] += bool(mine if r["sql"] else "UNSUPPORTED" in t["sql"])
            if prefix:
                model = grade(db, t, old[t["id"]]["output"])["status"] == "正確"
                both = mine if r["sql"] else model
                c["2B"] += model
                c["都用"] += bool(both)
                if model and not both:
                    print(f"  變錯：{t['id']} {t['question']}")
                if both and not model:
                    print(f"  變對：{t['id']} {t['question']}")
    total += c
    print(f"{name:8}{c['題數']:6}{c['回答']:10}{c['答錯']:10}{c['分類器']:12}" + (f"{c['2B']:9}{c['都用']:9}" if prefix else ""))
c = total
print(f"{'合計':6}{c['題數']:6}{c['回答']:10}{c['答錯']:10}{c['分類器']:12}" + (f"{c['2B']:9}{c['都用']:9}" if prefix else ""))
print(f"\n分類器沒轉交但答錯：{len(silent)} 題，每 100 題 {100 * len(silent) / c['題數']:.1f} 題")
print("\n".join(silent))
