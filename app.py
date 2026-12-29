"""查照片的本機網頁。只在 127.0.0.1 開啟，照片只讀不寫。
只有按下「開始匯入」時，才會執行 photos_to_sqlite.py 重建資料庫。

用法：python app.py [--open]
問題先由分類器（router.py）回答，它沒把握的才交給 2B 模型。沒有放模型檔的是基本版，沒把握的問題會顯示「無法判斷」。
平常直接執行 start_ui.bat（Mac 是 start_ui.command），有模型檔就會同時啟動 llama.cpp 模型服務。
"""
import argparse
import io
import json
import mimetypes
import re
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from contextlib import contextmanager
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from PIL import Image, ImageOps
import pillow_heif

import events
from eval import ask, extract
from router import Router

pillow_heif.register_heif_opener()
Image.MAX_IMAGE_PIXELS = 500_000_000  # 自己的全景照可能很大
HERE = Path(__file__).parent
MAX_ROWS = 500
MODEL_FILE = HERE / "models" / "photo-sql-v5-q8_0.gguf"  # 選配，沒有就是基本版
EVENT_NAMES = HERE / "event_names.json"  # 改過的事件名稱。photos.db 每次匯入都會重建，所以另外存
VIDEO = {".mov", ".mp4"}

ap = argparse.ArgumentParser()
ap.add_argument("--port", type=int, default=8765)
ap.add_argument("--db", type=Path, default=HERE / "photos.db")
ap.add_argument("--model-url", default="http://127.0.0.1:8000")
ap.add_argument("--open", action="store_true", help="啟動後開瀏覽器")
args = ap.parse_args()
SYSTEM = (HERE / "system_prompt.txt").read_text(encoding="utf-8").strip()


@contextmanager
def connect():
    """唯讀開啟，用完或出錯都會關閉。沒關的話，Windows 不能在匯入後換上新資料庫。"""
    con = sqlite3.connect(f"file:{args.db.resolve().as_posix()}?mode=ro", uri=True)
    try:
        yield con
    finally:
        con.close()


def only_photos(action, arg1, arg2, dbname, source):
    """模型的 SQL 只能讀 photos，看不到檔案路徑，也不能寫入。"""
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ and arg1 == "photos":
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def query(sql):
    with connect() as con:
        end = time.monotonic() + 5
        con.set_authorizer(only_photos)
        con.set_progress_handler(lambda: time.monotonic() > end, 10000)
        cur = con.execute(sql)
        rows = cur.fetchmany(MAX_ROWS + 1)
        return [d[0] for d in cur.description], rows


def gallery(rows):
    with connect() as con:
        items = []
        for name, taken in dict.fromkeys(rows):  # 不同資料夾可能有同名同時間的檔案，各列一次就好
            for uuid, region, city, place, video in con.execute(
                    "SELECT uuid, region, city, place_name, is_video FROM photos WHERE filename IS ? AND taken_at IS ?", (name, taken)):
                items.append({"id": uuid, "name": name, "taken": taken, "video": bool(video),
                              "where": " ".join(x for x in (region, city) if x) + (f"（{place}）" if place else "")})
    return items


@lru_cache(maxsize=1)
def router(imported_at):
    """地名清單來自資料庫，所以重新匯入後（檔案時間改變）要重建。"""
    with connect() as con:
        return Router(con)


# 模型訓練後仍會答錯的兩種問題，在這裡擋下來，不顯示錯的數字
MOVING_HOLIDAY = re.compile(
    r"中秋(?![天季意])|端午|母親節|除夕|春節|農曆|大年初|(?<![拍去錄看照])過年(?![輕紀糕底終貨])|元宵|七夕|清明(?!上河)|重陽節|中元節|冬至|感恩節|復活節")
FULL_DATE = re.compile(r"[\d一二三四五六七八九十]+\s*(?:月\s*[\d一二三四五六七八九十]+\s*[日號]|/\s*\d+)")
SHIFEN = re.compile(r"(?<![點時\d二三四五六七八九])十分(?![鐘之\d一二三四五六七八九])")
SHIFEN_SURE = re.compile(r"[在去到]十分(?![鐘之])|十分(?:拍|錄|的照片|的影片|老街|瀑布)")  # 「十分好看」不是地名
SHIFEN_SQL = re.compile(r"LIKE '%十分(?:老街|大?瀑布|車站|風景區|吊橋|崠步道)?%'")


def moving_holiday(question):
    """回傳問句裡每年日期不同的節日。問句已經寫出幾月幾日就不用擋。"""
    m = MOVING_HOLIDAY.search(question)
    return m[0] if m and not FULL_DATE.search(question) else None


def missed_shifen(question, sql):
    """問的是「十分」這個地方，SQL 卻沒有用它當條件。"""
    if "UNSUPPORTED" in sql:
        return bool(SHIFEN_SURE.search(question)) and "十分鐘" not in question
    return bool(SHIFEN.search(question)) and not SHIFEN_SQL.search(sql)


def answer(question):
    if not args.db.exists():
        return {"kind": "empty"}
    holiday = moving_holiday(question)
    if holiday:
        return {"kind": "unsupported", "reason": f"「{holiday}」每年的日期不同，資料庫沒有對照。請改問日期，例如「2023年9月29日拍了幾張照片」。"}
    sql, out = router(args.db.stat().st_mtime_ns).explain(question)["sql"], {"by": "分類器"}
    if not sql:
        start = time.monotonic()
        try:
            text, _ = ask(args.model_url, SYSTEM, question)
        except (urllib.error.URLError, OSError):
            return {"kind": "offline" if MODEL_FILE.exists() else "unsure"}
        out = {"by": "模型", "seconds": round(time.monotonic() - start, 1)}
        sql, _ = extract(text)
        if not sql:
            return {**out, "kind": "error", "sql": text, "error": "模型沒有產生 SQL"}
    # SQLite 由早到晚排序時，沒有時間的會排最前面，改成排最後，否則「最早的照片」會答錯
    sql = re.sub(r"ORDER BY taken_at(?: ASC)?(?=\s*(?:LIMIT\b|;|$))", "ORDER BY taken_at NULLS LAST", sql)
    out["sql"] = sql
    try:
        cols, rows = query(sql)
    except (sqlite3.Error, sqlite3.Warning) as e:
        return {**out, "kind": "error", "error": str(e)}
    out["more"], rows = len(rows) > MAX_ROWS, rows[:MAX_ROWS]
    if missed_shifen(question, sql):
        return {**out, "kind": "check", "place": "十分", "error": "模型沒有把「十分」當成地名，算出來的答案不對，所以不顯示。"}
    if rows == [("UNSUPPORTED",)]:
        return {**out, "kind": "unsupported"}
    if cols == ["filename", "taken_at"]:
        return {**out, "kind": "gallery", "items": gallery(rows)}
    if len(rows) == 1 and len(cols) == 1:
        video, photo = "is_video = 1" in sql, "is_video = 0" in sql
        return {**out, "kind": "number", "value": rows[0][0],
                "unit": "支影片" if video and not photo else "張照片" if photo and not video else ""}
    return {**out, "kind": "table", "columns": cols, "rows": rows}


def places():
    """地圖要的資料：每個縣市幾筆、去過哪些景點。"""
    with connect() as con:
        counties = dict(con.execute("SELECT region, COUNT(*) FROM photos WHERE region IS NOT NULL GROUP BY region"))
        abroad, unknown = con.execute(
            "SELECT SUM(latitude IS NOT NULL AND region IS NULL), SUM(latitude IS NULL) FROM photos").fetchone()
        rows = con.execute("""
            SELECT name, places.latitude, places.longitude, COUNT(*), COUNT(DISTINCT date(taken_at)), date(MIN(taken_at)), date(MAX(taken_at))
            FROM visits JOIN places USING (name) JOIN photos USING (uuid) GROUP BY name ORDER BY COUNT(*) DESC""").fetchall()
        # 景點算在哪個縣市，看那裡的照片多數在哪
        region = dict(con.execute("""SELECT name, region FROM (SELECT name, region, COUNT(*) AS n FROM visits JOIN photos USING (uuid)
            WHERE region IS NOT NULL GROUP BY name, region) GROUP BY name HAVING n = MAX(n)"""))
    return {"counties": counties, "abroad": abroad or 0, "unknown": unknown or 0,
            "places": [{"name": n, "lat": a, "lon": o, "n": c, "days": d, "first": f or "", "last": e or "", "region": region.get(n)}
                       for n, a, o, c, d, f, e in rows]}


def photos_at(name):
    with connect() as con:
        rows = con.execute("""SELECT uuid, filename, taken_at FROM visits JOIN photos USING (uuid) WHERE name = ?
            ORDER BY taken_at NULLS LAST""", (name,)).fetchall()
    ids, more, rows = {r[0] for r in rows}, len(rows) > MAX_ROWS, [r[1:] for r in rows[:MAX_ROWS]]
    return {"kind": "gallery", "more": more, "items": [i for i in gallery(rows) if i["id"] in ids]}


def event_list(year, q):
    if not args.db.exists():
        return {"years": [], "events": []}
    with connect() as con:
        return events.listing(events.load(con, EVENT_NAMES), int(year) if year.isdecimal() else None, q)


def find_event(event_id):
    if not args.db.exists():
        return None
    with connect() as con:
        return events.find(events.load(con, EVENT_NAMES), event_id)


def event_photos(event_id):
    """一個事件的全部照片，每筆的格式和 gallery() 相同。"""
    event = find_event(event_id)
    if not event:
        return None
    items = []
    with connect() as con:
        for uuid in event["ids"]:
            name, taken, region, city, place, video = con.execute(
                "SELECT filename, taken_at, region, city, place_name, is_video FROM photos WHERE uuid = ?", (uuid,)).fetchone()
            items.append({"id": uuid, "name": name, "taken": taken, "video": bool(video),
                          "where": " ".join(x for x in (region, city) if x) + (f"（{place}）" if place else "")})
    return {"id": event["id"], "name": event["name"], "items": items}


# 選資料夾的視窗要由本機程式開，瀏覽器為了安全不會把完整路徑告訴網頁
WINDOWS_PICK = """import sys, tkinter
from tkinter import filedialog
root = tkinter.Tk(); root.withdraw(); root.attributes('-topmost', True)
sys.stdout.reconfigure(encoding='utf-8')
print(filedialog.askdirectory(parent=root, title='選擇照片資料夾', mustexist=True))"""
MAC_PICK = 'tell application "System Events"\nactivate\nPOSIX path of (choose folder with prompt "選擇照片資料夾")\nend tell'
picking = threading.Lock()


def pick_folder():
    """開啟系統的選資料夾視窗。按取消時 folder 是空字串。"""
    if not picking.acquire(blocking=False):
        return {"error": "選資料夾的視窗已經開著，可能被其他視窗蓋住"}
    try:
        command = ["osascript", "-e", MAC_PICK] if sys.platform == "darwin" else [sys.executable, "-c", WINDOWS_PICK]
        r = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace")
        folder = r.stdout.strip()
        if r.returncode and "-128" not in r.stderr:  # -128 是 Mac 按了取消
            return {"error": "開不了選資料夾的視窗，請直接貼上路徑"}
        return {"folder": str(Path(folder)) if folder else ""}
    except OSError:
        return {"error": "開不了選資料夾的視窗，請直接貼上路徑"}
    finally:
        picking.release()


class Importer:
    """在背景執行 photos_to_sqlite.py，一次只跑一個。"""

    def __init__(self):
        self.lock, self.process = threading.Lock(), None
        self.state = {"state": "idle", "done": 0, "total": 0, "message": ""}

    def start(self, folders, exclude):
        for f in folders:
            if not Path(f).is_absolute() or not Path(f).is_dir():
                return {"error": f"找不到資料夾：{f}"}
        if not folders:
            return {"error": "還沒有選資料夾"}
        if any(x.startswith("-") for x in exclude):
            return {"error": "排除的資料夾名稱不能用 - 開頭"}
        with self.lock:
            if self.state["state"] == "running":
                return {"error": "正在匯入，請等它做完"}
            command = [sys.executable, "-X", "utf8", str(HERE / "photos_to_sqlite.py"), *folders, "-o", str(args.db)]
            if exclude:
                command += ["--exclude", *exclude]
            self.process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                            encoding="utf-8", errors="replace")
            self.state = {"state": "running", "done": 0, "total": 0, "message": ""}
        threading.Thread(target=self.watch, args=(self.process,), daemon=True).start()
        return self.state

    def watch(self, process):
        last = summary = ""
        for line in process.stdout:
            line = line.strip()
            if m := re.fullmatch(r"進度 (\d+)/(\d+)", line):
                self.state = {**self.state, "done": int(m[1]), "total": int(m[2])}
            elif line:
                last = line
                if line.startswith("總數"):
                    summary = line
        ok = process.wait() == 0
        if self.state["state"] == "running":
            self.state = {**self.state, "state": "done" if ok else "error", "message": summary if ok else last or "匯入失敗"}

    def cancel(self):
        with self.lock:
            if self.state["state"] == "running":
                self.state = {**self.state, "state": "cancelled", "message": "已取消，原本的資料沒有變"}
                self.process.terminate()
        return self.state


importer = Importer()


def source():
    """上次匯入時選的資料夾，給畫面預先填好。"""
    if not args.db.exists():
        return {"folders": [], "exclude": []}
    with connect() as con:
        try:
            rows = con.execute("SELECT kind, value FROM source").fetchall()
        except sqlite3.OperationalError:  # 舊版程式建的資料庫沒有這張表
            rows = []
    return {"folders": [v for k, v in rows if k == "folder"], "exclude": [v for k, v in rows if k == "exclude"]}


def path_of(uuid):
    with connect() as con:
        row = con.execute("SELECT path FROM files WHERE uuid = ?", (uuid,)).fetchone()
    return Path(row[0]) if row else None


@lru_cache(maxsize=600)
def thumbnail(uuid, size):
    with Image.open(path_of(uuid)) as im:
        im.draft("RGB", (size, size))
        im = ImageOps.exif_transpose(im).convert("RGB")
        im.thumbnail((size, size))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=82)
    return buf.getvalue()


class Handler(BaseHTTPRequestHandler):
    def send(self, code, data, kind="application/json; charset=utf-8", cache=False):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "private, max-age=3600" if cache else "no-store")
        self.end_headers()
        self.wfile.write(data)

    def local(self):
        """擋掉別的網站借瀏覽器連進來。"""
        ok = self.headers.get("Host") in (f"127.0.0.1:{args.port}", f"localhost:{args.port}")
        if not ok:
            self.send(403, {"error": "只接受本機連線"})
        return ok

    def do_GET(self):
        if not self.local():
            return
        url = urlparse(self.path)
        parts = url.path.strip("/").split("/")
        try:
            if url.path == "/":
                return self.send(200, (HERE / "web" / "index.html").read_bytes(), "text/html; charset=utf-8")
            if url.path == "/taiwan.json":
                return self.send(200, (HERE / "web" / "taiwan.json").read_bytes())
            if url.path == "/api/import":
                return self.send(200, {**importer.state, **source()})
            if url.path == "/api/map" and args.db.exists():
                return self.send(200, places())
            if url.path == "/api/place" and args.db.exists():
                return self.send(200, photos_at(parse_qs(url.query).get("name", [""])[0]))
            if url.path == "/api/events":
                params = parse_qs(url.query, keep_blank_values=True)
                return self.send(200, event_list(params.get("year", [""])[0], params.get("q", [None])[0]))
            if parts[:2] == ["api", "events"] and len(parts) == 3:
                event = event_photos(parts[2])
                return self.send(200, event) if event else self.send(404, {"error": "找不到這個事件"})
            if url.path == "/api/status":
                return self.send(200, status())
            if parts[0] == "thumb" and len(parts) == 2:
                size = 1600 if parse_qs(url.query).get("size") == ["large"] else 360
                return self.send(200, thumbnail(parts[1], size), "image/jpeg", cache=True)
            if parts[0] == "video" and len(parts) == 2:
                p = path_of(parts[1])
                if p and p.suffix.lower() in VIDEO:
                    return self.send(200, p.read_bytes(), mimetypes.guess_type(p.name)[0] or "video/mp4")
        except sqlite3.Error as e:  # 例如舊版程式建的資料庫，少了地圖要的表
            return self.send(500, {"error": str(e)})
        except (OSError, TypeError, AttributeError):
            pass
        self.send(404, {"error": "找不到"})

    def do_POST(self):
        if not self.local():
            return
        # 規定要用 JSON，別的網站就不能用表單偷偷送出要求
        if self.headers.get_content_type() != "application/json":
            return self.send(404, {"error": "找不到"})
        try:
            body = json.loads(self.rfile.read(min(int(self.headers["Content-Length"]), 10000)))
            if self.path == "/api/pick":
                return self.send(200, pick_folder())
            if self.path == "/api/import/cancel":
                return self.send(200, importer.cancel())
            if self.path == "/api/import":
                folders, exclude = ([str(x).strip() for x in body[k] if str(x).strip()] for k in ("folders", "exclude"))
                return self.send(200, importer.start(folders, exclude))
            parts = self.path.strip("/").split("/")
            if parts[:2] == ["api", "events"] and len(parts) == 3:
                name = body["name"].strip()
                if not 1 <= len(name) <= 50:
                    return self.send(400, {"error": "名稱要在 1 到 50 個字之間"})
                event = find_event(parts[2])
                if not event:
                    return self.send(404, {"error": "找不到這個事件"})
                events.rename(EVENT_NAMES, event["ids"], name)
                return self.send(200, {"name": name})
            if self.path != "/api/ask":
                return self.send(404, {"error": "找不到"})
            question = body["question"].strip()
        except (ValueError, KeyError, TypeError, AttributeError):
            return self.send(400, {"error": "問題格式不對"})
        if not question or len(question) > 200:
            return self.send(400, {"error": "問題要在 1 到 200 個字之間"})
        self.send(200, answer(question))

    def log_message(self, *a):
        pass


def status():
    ready = args.db.exists()
    photos = videos = first = last = None
    if ready:
        with connect() as con:
            photos, videos, first, last = con.execute(
                "SELECT SUM(is_video = 0), SUM(is_video = 1), MIN(taken_at), MAX(taken_at) FROM photos").fetchone()
    try:
        with urllib.request.urlopen(f"{args.model_url}/v1/models", timeout=2) as r:
            model = json.load(r)["data"][0]["id"]
    except (urllib.error.URLError, OSError, ValueError, KeyError, IndexError):
        model = None
    return {"ready": ready, "photos": photos or 0, "videos": videos or 0, "first": (first or "")[:10], "last": (last or "")[:10], "model": model,
            "basic": model is None and not MODEL_FILE.exists()}


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    address = f"http://127.0.0.1:{args.port}"
    print(f"查照片：{address}", flush=True)
    if args.open:
        threading.Timer(0.5, webbrowser.open, [address]).start()
    server.serve_forever()
