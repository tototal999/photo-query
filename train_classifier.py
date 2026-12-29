"""訓練分類器，存成 classifier.json。只有訓練時需要 scikit-learn，使用時不用。

用法：python fake_db.py && python gen_data.py && python train_classifier.py
句型標籤從 train.jsonl 的標準 SQL 判斷，查不到的問題標成「轉交」。
信心門檻用 valid.jsonl 和 valid_router.jsonl 決定，不看考卷。
"""
import json
import re
import sqlite3
from pathlib import Path

from sklearn.feature_extraction.text import CountVectorizer
from sklearn.linear_model import LogisticRegression

from eval import run, same
from fake_db import build, extra_places
from router import KINDS, Router, grams

HERE = Path(__file__).parent
OUT = HERE / "classifier.json"


def label(sql):
    if "UNSUPPORTED" in sql:
        return "轉交"
    if "GROUP BY" in sql:
        return "哪個最多" if "n DESC" in sql else "分組統計"
    if "LIMIT" in sql:
        return "最早最新"
    return "計數" if "COUNT(*)" in sql else "列表"


def names(sql):
    return set(re.findall(r"LIKE '%(.*?)%'", sql))


def rows(name):
    for line in open(HERE / name, encoding="utf-8"):
        r = json.loads(line)
        yield (r["messages"][1]["content"], r["messages"][2]["content"]) if "messages" in r else (r["question"], r["sql"])


def save(weights, bias, threshold):
    OUT.write_text(json.dumps({"threshold": threshold, "bias": bias, "weights": weights}, ensure_ascii=False), encoding="utf-8")


def main():
    # 訓練題有假資料庫沒有的地名（例如東瀛以外的國外城市），遮不掉也沒關係，和實際使用時一樣
    db = HERE / "fake.db"
    build(db)
    con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    save({}, [0] * len(KINDS), 0)
    router = Router(con)
    train = list(rows("train.jsonl"))
    vec = CountVectorizer(analyzer=lambda q: grams(router.mask(q)[0]), min_df=2, binary=True)
    x, y = vec.fit_transform([q for q, _ in train]), [KINDS.index(label(s)) for _, s in train]
    clf = LogisticRegression(class_weight="balanced", max_iter=2000).fit(x, y)
    assert list(clf.classes_) == list(range(len(KINDS)))
    weights = {g: [round(float(v), 3) for v in clf.coef_[:, i]] for g, i in vec.vocabulary_.items()}
    bias = [round(float(v), 3) for v in clf.intercept_]
    save(weights, bias, 0)

    router, cases = Router(con), []
    for name in ("valid.jsonl", "valid_router.jsonl"):
        hit = 0
        for q, gold in rows(name):
            r = router.explain(q)
            hit += r["kind"] == label(gold)
            if r["sql"]:
                # 假資料庫沒有的地名，兩邊都是 0 也會相同，所以地名也要一樣
                ok = same(run(db, r["sql"])[0], run(db, gold)[0], "ORDER BY" in gold) and names(r["sql"]) == names(gold)
                cases.append((r["confidence"], ok, q, r["sql"]))
        print(f"{name}：句型判斷正確 {hit}/{len(list(rows(name)))}")
    # 由低到高試門檻，取第一個全部答對的；門檻越低，分類器答得越多
    for t in [x / 100 for x in range(30, 100, 5)]:
        kept = [c for c in cases if c[0] >= t]
        wrong = [c for c in kept if not c[1]]
        print(f"門檻 {t:.2f}：分類器回答 {len(kept)} 題，答錯 {len(wrong)}")
        for c in wrong:
            print("   ", *c)
        if not wrong:
            break
    save(weights, bias, t)
    print(f"門檻 {t}，特徵 {len(weights)} 個，{OUT.stat().st_size // 1024} KB")


if __name__ == "__main__":
    main()
