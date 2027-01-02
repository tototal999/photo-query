"""同一組要求送給 Python 版和 Rust 版的網頁後端，回應要相同。用法：python test_server.py <Python 版資料夾> <Rust 執行檔與前置指令...>"""
import collections, io, itertools, json, random, shutil, sqlite3, subprocess, sys, tempfile, threading, time, urllib.error, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from PIL import Image, ImageChops, ImageStat
import pillow_heif; pillow_heif.register_heif_opener()
py, exe = Path(sys.argv[1]).resolve(), sys.argv[2:]
sys.path.insert(0, str(py))
from fake_db import build, extra_places
rng = random.Random(5); count = collections.Counter(); shown = collections.Counter()

def qa(group, name, a, b):
    ok = a == b; count[group, ok] += 1
    if not ok and shown[group] < 4:
        shown[group] += 1; print(f"QA_RESULT|STATUS:FAIL|{group}：{name}|EXPECTED:{str(a)[:330]}|ACTUAL:{str(b)[:330]}", flush=True)

tests = [json.loads(x) for n in ("", 2, 3, 4, 5) for x in open(py / f"test{n}.jsonl", encoding="utf-8")]
gold = {t["question"]: t["sql"] for t in tests}
Y = "strftime('%Y', taken_at)"
ODD = ["SELECT path FROM files;", "DELETE FROM photos;", "SELECT * FROM 沒有;", "我不知道", "<think>想</think>```sql\nSELECT COUNT(*) FROM photos WHERE is_video = 0;\n```", "SELECT COUNT(*) AS n FROM photos;",
       f"SELECT {Y} AS y, COUNT(*) AS n FROM photos GROUP BY y ORDER BY n ASC LIMIT 1;", "SELECT filename, taken_at FROM photos WHERE is_video = 0 ORDER BY taken_at;", "SELECT filename, taken_at FROM photos ORDER BY taken_at ASC LIMIT 3",
       "SELECT 'UNSUPPORTED';", "SELECT COUNT(*) FROM photos WHERE place_name LIKE '%十分%' AND is_video = 0;", "SELECT COUNT(*) FROM photos WHERE is_video = 1", "SELECT AVG(latitude) FROM photos;", "SELECT COUNT(*) FROM photos, photos a, photos b, photos c;",
       "SELECT filename, taken_at FROM photos WHERE taken_at IS NULL;", f"SELECT {Y}, COUNT(*) FROM photos WHERE is_video = 0 GROUP BY {Y} ORDER BY 2 DESC LIMIT 2;", "ATTACH 'x' AS y;", "WITH a AS (SELECT * FROM photos) SELECT COUNT(*) FROM a;"]

class Model(BaseHTTPRequestHandler):
    def out(self, v):
        d = json.dumps(v).encode(); self.send_response(200); self.send_header("Content-Length", str(len(d))); self.end_headers(); self.wfile.write(d)
    def do_GET(self): self.out({"data": [{"id": "photo-sql-假的"}]})
    def do_POST(self):
        q = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["messages"][1]["content"]
        self.out({"choices": [{"message": {"content": ODD[int(q[3:])] if q.startswith("怪題目") else gold.get(q, ODD[sum(map(ord, q)) % len(ODD)])}, "finish_reason": "stop"}]})
    def log_message(self, *a): pass

def call(port, path, body=None, headers=None):
    data = body if isinstance(body, bytes) or body is None else json.dumps(body).encode()
    r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data, {**({"Content-Type": "application/json"} if data is not None else {}), **(headers or {})})
    try: r = urllib.request.urlopen(r, timeout=60)
    except urllib.error.HTTPError as e: r = e
    d, kind = r.read(), r.headers["Content-Type"]
    if "json" in kind:
        d = json.loads(d); (d.pop("seconds", None), d.pop("model_state", None)) if isinstance(d, dict) else 0
        if isinstance(d, dict) and path == "/api/map" and "places" in d: d["places"].sort(key=lambda p: p["name"])
        # 拍攝時間相同（或都沒有）的照片沒有固定先後，Python 版每次啟動也不同，所以同時間的先排好再比
        if isinstance(d, dict) and "items" in d: d["items"] = [x for _, g in itertools.groupby(d["items"], lambda x: x["taken"]) for x in sorted(g, key=lambda x: x["id"])]
    return r.status, kind, d

with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp).resolve(); model = ThreadingHTTPServer(("127.0.0.1", 9100), Model); threading.Thread(target=model.serve_forever, daemon=True).start()
    a, b = tmp / "py", tmp / "rs"
    shutil.copytree(py, a, ignore=shutil.ignore_patterns(".git", "rust", "town_boundary", "docs")); (a / "town_boundary").mkdir(); shutil.copy(py / "town_boundary/town.zip", a / "town_boundary")
    b.mkdir(); pics = tmp / "圖"; pics.mkdir()
    for i, size in enumerate([(900, 500), (500, 900), (64, 64)]): Image.linear_gradient("L").resize(size).convert("RGB").save(pics / f"h{i}.heic", quality=90)
    for o in range(1, 9):
        im = Image.linear_gradient("L").resize((900, 500)).convert("RGB"); im.paste((255, 0, 0), (0, 0, 200, 90)); e = Image.Exif(); e[0x112] = o; im.save(pics / f"o{o}.jpg", exif=e, quality=95)
    Image.new("RGBA", (300, 200), (10, 200, 30, 255)).save(pics / "a.png"); Image.new("P", (100, 3000), 5).save(pics / "b.gif"); (pics / "bad.jpg").write_bytes(b"x"); (pics / "v.mov").write_bytes(b"movie" * 99)
    files = sorted(p for p in pics.iterdir() if p.suffix != ".mov")
    build(a / "photos.db", extra=extra_places(tests)); con = sqlite3.connect(a / "photos.db")
    with con:
        con.execute("UPDATE photos SET taken_at = NULL WHERE abs(random()) % 15 = 0 AND rowid % 7 = 0")
        con.executescript("CREATE TABLE files (uuid TEXT PRIMARY KEY, path TEXT); CREATE TABLE places (name TEXT PRIMARY KEY, latitude REAL, longitude REAL); CREATE TABLE visits (uuid TEXT, name TEXT); CREATE TABLE auto_tags (uuid TEXT, tag TEXT, PRIMARY KEY (uuid, tag)); CREATE TABLE copies (uuid TEXT PRIMARY KEY, kept TEXT, path TEXT); CREATE TABLE source (kind TEXT, value TEXT)")
        rows = con.execute("SELECT uuid, place_name, is_video, latitude, longitude FROM photos ORDER BY uuid").fetchall()
        for i, (u, p, v, lat, lon) in enumerate(rows):
            con.execute("INSERT INTO files VALUES (?,?)", (u, str(pics / "v.mov" if v else files[i % len(files)])))
            for n in (p or "").split("、"):
                if n: con.execute("INSERT INTO visits VALUES (?,?)", (u, n)); con.execute("INSERT OR IGNORE INTO places VALUES (?,?,?)", (n, lat, lon))
            if not v:
                for t, k in (("截圖", 9), ("家人", 5), ("慶生", 31)):
                    if rng.randrange(k) == 0: con.execute("INSERT INTO auto_tags VALUES (?,?)", (u, t))
        ids = [r[0] for r in rows if not r[2]]; vid = next(r[0] for r in rows if r[2])
        con.executemany("INSERT INTO copies VALUES (?,?,'x')", [(f"c{i}", u) for i, u in enumerate(ids[:3000])]); con.execute("INSERT INTO source VALUES ('folder', '/x'), ('exclude', '存圖')")
    con.close(); shutil.copy2(a / "photos.db", b / "photos.db")
    for f in ("landmarks.csv", "attractions.csv", "標籤設定.txt"): shutil.copy(py / f, b)
    procs = [subprocess.Popen([sys.executable, str(a / "app.py"), "--port", "9001", "--model-url", "http://127.0.0.1:9100"], stdout=subprocess.DEVNULL),
             subprocess.Popen([*exe, "serve", str(b / "photos.db"), "--port", "9002", "--model-url", "http://127.0.0.1:9100"], stdout=subprocess.DEVNULL)]
    try:
        for port in (9001, 9002):
            for _ in range(150):
                try: call(port, "/api/status"); break
                except OSError: time.sleep(.1)
        slow = []; times = collections.defaultdict(float)
        def both(group, path, body=None, headers=None):
            out = []
            for port in (9001, 9002):
                t = time.time(); out.append(call(port, path, body, headers)); times[port] += time.time() - t; slow.append((round(time.time() - t, 2), port, str(body or path)[:40]))
            qa(group, f"{path} {str(body)[:60]}", *out); return out[0][2]
        # 首頁的文字刻意不同，只比狀態和格式
        def home(headers=None): qa("讀取", "/", *(call(p, "/", headers=headers)[:2] for p in (9001, 9002)))
        ask = lambda q: both("問題", "/api/ask", {"question": q})
        home()
        for path in ("/taiwan.json", "/api/status", "/api/map", "/api/tags", "/api/untimed", "/api/import", "/沒有", "/api/events/沒有", "/thumb/沒有", "/video/" + vid, "/video/" + ids[0], "/api/place?name=" + urllib.parse.quote("墾丁"), "/api/place?name=x"): both("讀取", urllib.parse.quote(path, safe="/?=%"))
        both("讀取", "/", headers={"Host": "evil.com"})
        ev = both("事件", "/api/events"); eids = []
        for y in ev["years"]: eids += [e["id"] for e in both("事件", f"/api/events?year={y}")["events"][:3]]
        for q in ("", "墾丁", "高 雄", "沒這個", "x%20"): both("事件", "/api/events?q=" + urllib.parse.quote(q, safe="%"))
        for e in eids: both("事件", f"/api/events/{e}")
        for e, n in zip(eids, (" 環島 ", "", "長" * 51, 5)): both("事件", f"/api/events/{e}", {"name": n})
        both("事件", "/api/events?q=" + urllib.parse.quote("環島")); both("事件", "/api/events/沒有".encode().decode("latin-1") if 0 else "/api/events/none", {"name": "a"})
        for t in tests: ask(t["question"])
        for i in range(len(ODD)): ask(f"怪題目{i}")
        bits = ["去年拍了幾張", "拍了幾張照片", "哪一年拍最多照片", "最早的一張照片", "台南拍了多少", "列出照片", "幾支影片", "最早是什麼時候", "有哪些", "去年", "哪一天最多？", ""]
        for h in ("凌晨", "早上", "在下午", "晚上的時候", "早上和晚上", "下午3點", "上午茶", "中午", "下午茶"): [ask(h + x) for x in bits[:6]]; ask("除了" + h + "拍了幾張照片")
        for q in ("中秋節拍了幾張", "2023年9月29日中秋拍了幾張照片", "過年拍了幾張照片", "在十分拍了幾張照片", "十分好看的照片有幾張", "下午十分拍了幾張照片", "十分鐘", "", " ", "長" * 201, "去年過年拍的"): ask(q)
        def tagged():
            for t in ("#家人", "#家人 ", "#截圖", "-#截圖", "不要 #截圖 ", "#家人 -#截圖 ", "#家人#慶生", "#沒有", "＃家人們", "#家人台南", "－＃截圖，", "#旅行", "#寵物"):
                for x in bits: ask(t + x)
                ask("去年拍了幾張" + t); ask("早上拍了幾張 " + t)
        tagged()
        def change(action, body): both("標籤", "/api/tags/" + action, body); both("標籤", "/api/tags")
        change("add", {"ids": ids[:50] + ids[:3] + [vid, "none"], "tags": "#旅行 家人"}); change("remove", {"ids": ids[20:60], "tags": "家人、截圖"}); change("add", {"ids": ids[10:30], "tags": "寵物"})
        change("add", {"ids": ids[:2], "tags": ""}); change("add", {"ids": ids[:2], "tags": "長" * 21}); change("add", {"ids": ids[:2], "tags": "a=b"}); change("add", {"tags": "a"})
        change("rename", {"name": "慶生", "new": "生日"}); change("rename", {"name": "旅行", "new": "家人"}); change("rename", {"name": "旅行", "new": "家人", "merge": True}); change("rename", {"name": "家人", "new": "家人"}); change("rename", {"name": "沒有", "new": "x"}); change("rename", {"name": "家人", "new": "a b"})
        change("delete", {"name": "截圖"}); tagged(); change("restore", {"name": "截圖"}); change("rename", {"name": "家人", "new": "家族"}); change("restore", {"name": "家人"}); both("標籤", "/api/tags/none", {})
        both("錯誤格式", "/api/ask", {"question": 5}); both("錯誤格式", "/api/ask", b"{x"); both("錯誤格式", "/api/ask", b"{}", {"Content-Type": "text/plain"}); both("錯誤格式", "/api/ask", []); both("錯誤格式", "/none", {})
        for body in ({"folders": [], "exclude": []}, {"folders": ["/沒有"], "exclude": []}, {"folders": [str(pics)], "exclude": ["-x"]}, {"folders": 1}): both("匯入", "/api/import", body)
        worst = 0
        for i, f in enumerate(files):
            for s in ("", "?size=large"):
                x, y = (call(p, f"/thumb/{rows[i][0]}{s}") for p in (9001, 9002))
                if rows[i][2]: continue
                qa("縮圖", f.name, x[:2], y[:2])
                if x[0] == 200:
                    m, n = (Image.open(io.BytesIO(d[2])) for d in (x, y)); qa("縮圖", f"{f.name} 大小", m.size, n.size)
                    if m.size == n.size: d = sum(ImageStat.Stat(ImageChops.difference(m, n)).mean) / 3; worst = max(worst, d); qa("縮圖", f"{f.name} 平均差小於 3：{d:.2f}", True, d < 3)
        # 匯入後換上新資料庫
        both("匯入", "/api/import", {"folders": [str(pics)], "exclude": []})
        for port in (9001, 9002):
            for _ in range(200):
                if call(port, "/api/import")[2]["state"] != "running": break
                time.sleep(.05)
        both("匯入", "/api/import"); both("匯入", "/api/status"); ask("拍了幾張照片"); both("匯入", "/api/untimed")
        model.shutdown(); model.server_close(); ask("今天心情如何"); both("讀取", "/api/status")
    finally: [p.kill() for p in procs]
for g in dict.fromkeys(k[0] for k in count): print(f"{g}：相同 {count[g, True]}，不同 {count[g, False]}")
print(f"縮圖平均差最大 {worst:.2f}，總耗時 Python {times[9001]:.1f} 秒、Rust {times[9002]:.1f} 秒")
print('最慢', sorted(slow, reverse=True)[:8])
