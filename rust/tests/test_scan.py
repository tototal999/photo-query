"""用假照片比對 Python 版和 Rust 版的匯入，每張表都要相同。用法：python test_scan.py <Python 版資料夾> <Rust 執行檔>"""
import json, random, shutil, sqlite3, struct, subprocess, sys, tempfile, time
from datetime import datetime, timedelta
from pathlib import Path
from PIL import Image, PngImagePlugin
import pillow_heif; pillow_heif.register_heif_opener()
py, exe = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
rng, fails = random.Random(7), 0
TABLES = ("photos", "files", "places", "visits", "auto_tags", "copies", "source")

def qa(name, a, b):
    global fails
    fails += a != b
    print(f"QA_RESULT|STATUS:{'PASS' if a == b else 'FAIL'}|{name}|EXPECTED:{str(a)[:150]}|ACTUAL:{str(b)[:150]}", flush=True)

def dms(x):
    x = abs(x); d = int(x); m = int((x - d) * 60)
    return float(d), float(m), round((x - d - m / 60) * 3600, 4)

def exif(t=None, pos=None, make="Apple", comment=None):
    e = Image.Exif()
    if make: e[0x10F] = make
    if t: e.get_ifd(0x8769)[0x9003] = t if isinstance(t, str) else f"{t:%Y:%m:%d %H:%M:%S}"
    if comment: e.get_ifd(0x8769)[0x9286] = b"ASCII\0\0\0" + comment.encode()
    if pos: e.get_ifd(0x8825).update({1: "N" if pos[0] >= 0 else "S", 2: dms(pos[0]), 3: "E" if pos[1] >= 0 else "W", 4: dms(pos[1])})
    return e

def make(root):
    n = 0
    def save(name, e=None, **k):
        nonlocal n; n += 1
        p = root / name; p.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (8, 8), (n % 256, n // 256 % 256, 90)).save(p, **({"exif": e} if e else {}), **k)
        return p
    import csv
    spots = [(float(r["latitude"]), float(r["longitude"])) for f in ("attractions.csv", "landmarks.csv") for r in csv.DictReader(open(py / f, encoding="utf-8-sig"))]
    day = lambda: datetime(1990, 1, 1) + timedelta(seconds=rng.randrange(61 * 365 * 86400))
    for i in range(2500):  # 台灣附近隨機的點，含海上；一半貼著景點
        pos = (rng.uniform(21.8, 25.4), rng.uniform(119.3, 122.1)) if i % 2 else tuple(x + rng.uniform(-.004, .004) for x in rng.choice(spots[::40]))
        save(f"a/{i:04}.jpg", exif(day(), pos))
    for i in range(300): save(f"b/{i:03}.{rng.choice(['png', 'webp', 'heic', 'JPEG'])}", exif(day(), (rng.uniform(22, 25), rng.uniform(120.3, 121.4)), make=rng.choice(["Apple", None])))
    save("c/Screenshot_1.jpg"); save("c/plain.png"); save("c/x.gif"); save("c/note.jpg", exif(comment="Screenshot")); save("c/螢幕截圖 2.webp")
    save("c/20240229_101112.jpg"); save("c/20230229_101112.jpg"); save("c/zero.jpg", exif("0000:00:00 00:00:00", (0., 0.))); save("c/south.jpg", exif(day(), (-33.8, 151.2)))
    save("c/badtime.jpg", exif("2024:02:30 10:00:00")); save("c/oneDigit.jpg", exif("2024:2:3 1:02:03"))
    (root / "c/broken.jpg").write_bytes(b"hello"); (root / "c/empty.heic").write_bytes(b""); (root / "c/._x.jpg").write_bytes(b"x")
    (root / "c/fake.png").write_bytes((root / "a/0001.jpg").read_bytes() + b"1")  # 副檔名和內容不同
    for d in ("演唱會", "演唱會/深一層", "存圖", "CAPS"): save(f"{d}/p.jpg", exif(day()))
    for i in range(20):  # 內容相同的照片
        for d in ("z/", "0/", "演唱會/"): (root / d).mkdir(exist_ok=True); shutil.copyfile(root / f"a/{i:04}.jpg", root / d / f"copy{i}.jpg")
    def mov(name, body): (root / name).write_bytes(struct.pack(">I4s", 16, b"ftyp") + b"qt  \0\0\0\0" + struct.pack(">I4s", 8 + len(body), b"moov") + body)
    mov("a/0001.mov", b""); mov("a/0002_live.MOV", b""); mov("c/v1.mov", b"xx+22.6273+120.3014+012.3/"); mov("c/v2.mp4", b"+2.6+120.3/"); mov("c/20200101_000000.mov", b"nothing"); (root / "c/v3.mov").write_bytes(b"\0\0\0\0moov+25.0339+121.5645/")

with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp).resolve(); make(tmp / "照片"); db = {}
    rules = "[特定日子]\n3/15 = 慶生\n2/29 = 閏日\n2025/10/5 = 演唱會\n農曆 8/15 = 中秋\n農曆 12/30 = 除夕 家人\n農曆 1/1 = 春節\n農曆 6/30 = 月底\n[資料夾名稱]\n演唱會 = 演唱會\ncaps = 大寫\n"
    for who in ("py", "rs"):
        d = tmp / who; d.mkdir()
        for f in ("photos_to_sqlite.py", "tags.py", "events.py", "landmarks.csv", "attractions.csv"): shutil.copy(py / f, d)
        (d / "town_boundary").mkdir(); shutil.copy(py / "town_boundary/town.zip", d / "town_boundary"); (d / "標籤設定.txt").write_text(rules, encoding="utf-8")
        def run(extra=()):
            cmd = [sys.executable, str(d / "photos_to_sqlite.py"), str(tmp / "照片"), "-o", str(d / "photos.db")] if who == "py" else [str(exe), "scan", str(d / "photos.db"), str(tmp / "照片")]
            t = time.time(); r = subprocess.run([*cmd, *extra], capture_output=True, text=True, encoding="utf-8")
            print(f"  {who} {time.time() - t:.1f} 秒", r.stderr[-300:]); return r
        r = run(("--exclude", "存圖"))
        out = [x for x in r.stdout.splitlines() if x.startswith(("總數", "排除"))]
        con = sqlite3.connect(d / "photos.db"); first = {t: sorted(map(repr, con.execute(f"SELECT * FROM {t}"))) for t in TABLES}
        # 第二次匯入：留下的那張換人時，手動標籤和事件名稱要跟過去
        cp = con.execute("SELECT uuid, kept FROM copies ORDER BY path").fetchall(); con.close()
        sys.path.insert(0, str(py)); import tags
        with tags.store(d / "tags.db") as t:
            t.executemany("INSERT INTO manual VALUES (?,?,?,?)", [(cp[0][1], "寵物", 1, 5.0), (cp[0][0], "寵物", 0, 9.0), (cp[1][1], "家人", 1, 3.0), (cp[3][0], "旅行", 1, 4.0)])
        (d / "event_names.json").write_text(json.dumps({cp[0][1]: "環島", cp[5][0]: "生日"}, ensure_ascii=False), encoding="utf-8")
        for i in range(8): (tmp / f"照片/0/copy{i}.jpg").rename(tmp / f"照片/zz{i}.jpg")
        run()
        for i in range(8): (tmp / f"照片/zz{i}.jpg").rename(tmp / f"照片/0/copy{i}.jpg")
        con = sqlite3.connect(d / "photos.db"); second = {t: sorted(map(repr, con.execute(f"SELECT * FROM {t}"))) for t in TABLES}; con.close()
        con = sqlite3.connect(d / "tags.db"); manual = sorted(con.execute("SELECT * FROM manual")); con.close()
        bad = run(("--exclude", "沒有這個")); (d / "標籤設定.txt").write_text("[特定日子]\n13/1 = 壞\n", encoding="utf-8"); bad2 = run()
        db[who] = dict(out=out, first=first, second=second, manual=manual, names=json.loads((d / "event_names.json").read_text(encoding="utf-8")), code=(bad.returncode != 0, bad2.returncode != 0), prev=(d / "photos.prev.db").exists())
    a, b = db["py"], db["rs"]
    qa("摘要", a["out"], b["out"])
    for turn in ("first", "second"):
        for t in TABLES:
            x, y = set(a[turn][t]), set(b[turn][t])
            qa(f"{turn} {t} 筆數", len(a[turn][t]), len(b[turn][t])); qa(f"{turn} {t} 不同的列", ([], []), (sorted(x - y)[:3], sorted(y - x)[:3]))
    for k in ("manual", "names", "code", "prev"): qa(k, a[k], b[k])
print("FAIL", fails)
