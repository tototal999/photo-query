"""逐題比對 Python 版 router.py 和 Rust 版：SQL、句型、信心、轉交原因、查詢結果都要相同。
用法：python compare.py <Python 版資料夾> <train.jsonl> <Rust 執行檔與前置指令...>"""
import json, random, re, sqlite3, subprocess, sys, tempfile, time
from pathlib import Path
py, train, exe = Path(sys.argv[1]).resolve(), sys.argv[2], sys.argv[3:]
sys.path.insert(0, str(py))
from check_test import check
from eval import grade
from fake_db import build, extra_places
from router import Router

def read(p):
    for x in open(p, encoding="utf-8"):
        r = json.loads(x)
        yield r if "question" in r else {"question": r["messages"][1]["content"]}

def compare(name, db, tests, graded):
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    router, qs = Router(con), [t["question"] for t in tests]
    t0 = time.time()
    out = subprocess.run([*exe, "query", str(db)], input="\n".join(qs) + "\n", capture_output=True, text=True, encoding="utf-8")
    t1 = time.time()
    got = [json.loads(x) for x in out.stdout.splitlines()]
    if len(got) != len(qs): sys.exit(f"{name}：Rust 只回 {len(got)}/{len(qs)} 題\n{out.stderr[-800:]}")
    sql_diff = row_diff = refuse = ok = crash = 0
    cache = {}
    for t, r in zip(tests, got):
        try: p = router.explain(t["question"])
        except Exception as e:
            crash += 1; print("  Python 當掉：", t["question"], repr(e), "Rust：", r["why"]); continue
        if any(p[k] != r[k] for k in ("sql", "kind", "why")) or abs(p["confidence"] - r["confidence"]) > 0.0011:
            sql_diff += 1
            if sql_diff < 6: print("  不同：", t["question"], p, {k: r[k] for k in p})
        refuse += p["sql"] is None
        if p["sql"]:
            if p["sql"] not in cache: cache[p["sql"]] = [list(x) for x in con.execute(p["sql"])]
            row_diff += cache[p["sql"]] != r["rows"]
        elif r["rows"] is not None: row_diff += 1
        if graded: ok += bool(grade(db, t, r["sql"])["status"] == "正確" if r["sql"] else "UNSUPPORTED" in t["sql"])
    print(f"{name}：{len(qs)} 題，轉交 {refuse}，判斷不同 {sql_diff}，查詢結果不同 {row_diff}，Python 當掉 {crash}" + (f"，Rust 版答對 {ok}" if graded else "") + f"，Rust 耗時 {t1-t0:.1f} 秒", flush=True)
    con.close()

with tempfile.TemporaryDirectory() as tmp:
    db = Path(tmp) / "fake.db"
    for n in ("test", "test2", "test3", "test4", "test5"):
        tests = list(read(py / f"{n}.jsonl"))
        build(db, extra=extra_places(tests))
        bad, _ = check(db, tests)
        if bad: print(f"  {n} 今天考卷不合格 {len(bad)} 處：{bad[:2]}")
        compare(n, db, tests, True)
    if train != "-":
        rng = random.Random(1)
        base = [t["question"] for t in [*read(train), *read(py / "valid_router.jsonl")]]
        few = base
        compare("訓練題", db, [{"question": q} for q in few], False)
        # 隨機拼接和刪字，碰平常問不到的組合
        cut = lambda q: q[:rng.randint(1, len(q))]
        bits = ["最近0天", "最近兩天", "近三十天", "2024年3月", "2024/3/5", "2024-3", "２０２４年", "20２４年", "最近１２天", "大前年", "去年到現在", "最新的", "前3名", "前五個縣市", "前0個年份",
                "每個月", "台北", "臺南", "和高雄", "日本", "沒有GPS", "有定位的", "影片", "照片", "十張", "0張", "二十三張", "一二張", "由新到舊", "從最早的開始", "有我的照片", "幾張", "幾支", "哪一天", "最多", "最早", "第一張", "十月", "昨天", " ", "？", "a", "\x1f", "最近十十天"]
        odd = ["".join(rng.sample(bits, rng.randint(1, 4))) + (cut(rng.choice(base)) if rng.random() < .5 else "") for _ in range(3000)]
        odd += [q + b for b in bits for q in ("拍了幾張照片", "列出照片")] + [b + q for b in bits for q in ("拍了幾張照片", "的照片", "最早的照片")]
        odd = [q for q in odd if "十十" not in q] + ["最近十十天拍了幾張照片"]
        compare("隨機拼接", db, [{"question": q} for q in odd], False)
