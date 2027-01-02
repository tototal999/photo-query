//! 查照片的本機網頁。只在 127.0.0.1 開啟，照片只讀不寫。app.py 的移植。
use crate::ask::{App, Fail, thumbnail};
use crate::{events, photo, tags};
use rusqlite::OptionalExtension;
use serde_json::{Value, json};
use std::collections::{HashMap, HashSet};
use std::io::{BufRead, Read};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::{Arc, Mutex, MutexGuard};
use tiny_http::{Header, Method, Request, Response, Server};

const THREADS: usize = 8;

/// 在背景執行自己的 scan，一次只跑一個。
struct Importer {
    state: Mutex<(Value, Option<Child>)>,
}

impl Importer {
    fn lock(&self) -> MutexGuard<'_, (Value, Option<Child>)> {
        self.state.lock().unwrap_or_else(|e| e.into_inner())
    }

    fn start(self: &Arc<Self>, db: &Path, folders: &[String], exclude: &[String]) -> Result<Value, Fail> {
        if let Some(f) = folders.iter().find(|f| !Path::new(f).is_absolute() || !Path::new(f).is_dir()) {
            return Ok(json!({"error": format!("找不到資料夾：{f}")}));
        }
        if folders.is_empty() {
            return Ok(json!({"error": "還沒有選資料夾"}));
        }
        if exclude.iter().any(|x| x.starts_with('-')) {
            return Ok(json!({"error": "排除的資料夾名稱不能用 - 開頭"}));
        }
        let mut slot = self.lock();
        if slot.0["state"] == "running" {
            return Ok(json!({"error": "正在匯入，請等它做完"}));
        }
        let mut command = Command::new(std::env::current_exe()?);
        command.arg("scan").arg(db).args(folders);
        if !exclude.is_empty() {
            command.arg("--exclude").args(exclude);
        }
        let mut child = command.stdout(Stdio::piped()).stderr(Stdio::piped()).spawn()?;
        let (out, mut err) = (child.stdout.take().unwrap(), child.stderr.take().unwrap());
        *slot = (json!({"state": "running", "done": 0, "total": 0, "message": ""}), Some(child));
        let (me, state) = (self.clone(), slot.0.clone());
        std::thread::spawn(move || {
            let mut summary = String::new();
            for line in std::io::BufReader::new(out).lines().map_while(Result::ok) {
                if let Some((a, b)) = line.strip_prefix("進度 ").and_then(|x| x.split_once('/')) {
                    let mut slot = me.lock();
                    slot.0["done"] = json!(a.parse::<u64>().unwrap_or(0).max(slot.0["done"].as_u64().unwrap_or(0))); // 多條執行緒印的，順序可能顛倒
                    slot.0["total"] = json!(b.parse::<u64>().unwrap_or(0));
                } else if line.starts_with("總數") {
                    summary = line;
                }
            }
            let mut error = String::new();
            let _ = err.read_to_string(&mut error);
            let mut slot = me.lock();
            let ok = slot.1.take().is_some_and(|mut c| c.wait().is_ok_and(|s| s.success()));
            if slot.0["state"] == "running" {
                let error = error.trim().lines().last().unwrap_or("匯入失敗").to_string();
                slot.0["state"] = json!(if ok { "done" } else { "error" });
                slot.0["message"] = json!(if ok { summary } else { error });
            }
        });
        Ok(state)
    }

    fn cancel(&self) -> Value {
        let mut slot = self.lock();
        if slot.0["state"] == "running" {
            slot.0["state"] = json!("cancelled");
            slot.0["message"] = json!("已取消，原本的資料沒有變");
            if let Some(c) = &mut slot.1 {
                let _ = c.kill();
            }
        }
        slot.0.clone()
    }
}

struct Site {
    app: App,
    port: u16,
    importer: Arc<Importer>,
    model: Mutex<Option<Child>>, // 這個程式自己啟動的 2B
    thumbs: Mutex<HashMap<(String, u32), Vec<u8>>>,
    picking: Mutex<()>,
}

enum Reply {
    Json(u16, Value),
    Bytes(Vec<u8>, &'static str, bool),
    File(PathBuf),
}

fn missing(text: &str) -> Reply {
    Reply::Json(404, json!({"error": text}))
}

fn bad(text: &str) -> Reply {
    Reply::Json(400, json!({"error": text}))
}

fn strings(v: &Value) -> Option<Vec<String>> {
    Some(v.as_array()?.iter().map(|x| x.as_str().map_or_else(|| x.to_string(), String::from).trim().to_string()).filter(|x| !x.is_empty()).collect())
}

impl Site {
    fn header<'a>(r: &'a Request, name: &'static str) -> &'a str {
        r.headers().iter().find(|h| h.field.equiv(name)).map_or("", |h| h.value.as_str())
    }

    fn handle(&self, mut r: Request) {
        let host = Self::header(&r, "Host");
        let reply = if host != format!("127.0.0.1:{}", self.port) && host != format!("localhost:{}", self.port) {
            Reply::Json(403, json!({"error": "只接受本機連線"})) // 擋掉別的網站借瀏覽器連進來
        } else {
            let url = r.url().to_string();
            let result = match r.method() {
                Method::Get => self.get(&url),
                Method::Post => self.post(&url, &mut r),
                _ => Ok(missing("找不到")),
            };
            result.unwrap_or_else(|e| match e.downcast::<rusqlite::Error>() {
                Ok(e) => Reply::Json(500, json!({"error": e.to_string()})), // 例如舊版程式建的資料庫，少了地圖要的表
                Err(_) => missing("找不到"),
            })
        };
        let head = |name: &str, value: &str| Header::from_bytes(name, value).unwrap();
        let _ = match reply {
            Reply::Json(code, v) => r.respond(Response::from_data(v.to_string()).with_status_code(code)
                .with_header(head("Content-Type", "application/json; charset=utf-8")).with_header(head("Cache-Control", "no-store"))),
            Reply::Bytes(data, kind, cache) => r.respond(Response::from_data(data).with_header(head("Content-Type", kind))
                .with_header(head("Cache-Control", if cache { "private, max-age=3600" } else { "no-store" }))),
            Reply::File(p) => match std::fs::File::open(&p) {
                Ok(f) => r.respond(Response::from_file(f).with_header(head("Cache-Control", "no-store"))
                    .with_header(head("Content-Type", if photo::suffix(&p) == "mov" { "video/quicktime" } else { "video/mp4" }))),
                Err(_) => r.respond(Response::from_data(r#"{"error": "找不到"}"#).with_status_code(404)),
            },
        };
    }

    fn get(&self, url: &str) -> Result<Reply, Fail> {
        let (path, query) = url.split_once('?').unwrap_or((url, ""));
        let params: Vec<(String, String)> = form_urlencoded::parse(query.as_bytes()).into_owned().collect();
        let param = |name: &str| params.iter().find(|(k, _)| k == name).map(|(_, v)| v.as_str());
        let (parts, ready): (Vec<&str>, _) = (path.trim_matches('/').split('/').collect(), self.app.db.exists());
        Ok(match (path, parts.as_slice()) {
            ("/", _) => Reply::Bytes(include_bytes!("../index.html").to_vec(), "text/html; charset=utf-8", false),
            ("/taiwan.json", _) => Reply::Bytes(include_bytes!("../../web/taiwan.json").to_vec(), "application/json; charset=utf-8", false),
            ("/api/import", _) => {
                let mut state = self.importer.lock().0.clone();
                (state["folders"], state["exclude"]) = self.source();
                Reply::Json(200, state)
            }
            ("/api/map", _) if ready => Reply::Json(200, self.places()?),
            ("/api/place", _) if ready => Reply::Json(200, self.photos_at(param("name").unwrap_or(""))?),
            ("/api/events", _) if !ready => Reply::Json(200, json!({"years": [], "events": [], "untimed": 0})),
            ("/api/events", _) => {
                let con = self.app.connect()?;
                let mut out = events::listing(&events::load(&con, &self.names())?, param("year").and_then(|y| y.parse().ok()), param("q"));
                out["untimed"] = json!(con.query_row("SELECT COUNT(*) FROM photos WHERE is_video = 0 AND taken_at IS NULL", [], |r| r.get::<_, i64>(0))?);
                Reply::Json(200, out)
            }
            (_, ["api", "events", id]) => match self.event(id)? {
                None => missing("找不到這個事件"),
                Some(e) => {
                    let ids: HashSet<String> = e.ids.into_iter().collect();
                    Reply::Json(200, json!({"id": e.id, "name": e.name, "items": self.app.photos_where("taken_at IS NOT NULL", "taken_at, uuid", Some(&ids))?}))
                }
            },
            ("/api/tags", _) => Reply::Json(200, self.tag_list()?),
            ("/api/untimed", _) if ready => Reply::Json(200, json!({"kind": "gallery", "more": false, "items": self.app.photos_where("taken_at IS NULL", "path", None)?})),
            ("/api/status", _) => Reply::Json(200, self.status()?),
            (_, ["thumb", id]) => Reply::Bytes(self.thumb(id, if param("size") == Some("large") { 1600 } else { 360 })?, "image/jpeg", true),
            (_, ["video", id]) => self.app.path_of(id).filter(|p| photo::is_video(p)).map_or(missing("找不到"), Reply::File),
            _ => missing("找不到"),
        })
    }

    fn post(&self, url: &str, r: &mut Request) -> Result<Reply, Fail> {
        // 規定要用 JSON，別的網站就不能用表單偷偷送出要求
        if Self::header(r, "Content-Type").split(';').next().unwrap_or("").trim().to_lowercase() != "application/json" {
            return Ok(missing("找不到"));
        }
        let mut text = String::new();
        let read = r.as_reader().take(1_000_000).read_to_string(&mut text).is_ok();
        let Some(body) = read.then(|| serde_json::from_str::<Value>(&text).ok()).flatten() else { return Ok(bad("問題格式不對")) };
        let parts: Vec<&str> = url.trim_matches('/').split('/').collect();
        Ok(match (url, parts.as_slice()) {
            ("/api/pick", _) => Reply::Json(200, self.pick()),
            ("/api/import/cancel", _) => Reply::Json(200, self.importer.cancel()),
            ("/api/import", _) => match (strings(&body["folders"]), strings(&body["exclude"])) {
                (Some(f), Some(e)) => Reply::Json(200, self.importer.start(&self.app.db, &f, &e)?),
                _ => bad("問題格式不對"),
            },
            (_, ["api", "events", id]) => {
                let Some(name) = body["name"].as_str().map(str::trim) else { return Ok(bad("問題格式不對")) };
                if !(1..=50).contains(&name.chars().count()) {
                    return Ok(bad("名稱要在 1 到 50 個字之間"));
                }
                let Some(e) = self.event(id)? else { return Ok(missing("找不到這個事件")) };
                // 名稱也記在重複檔上，下次匯入換成留它們時才不會用到舊名稱
                let ids: HashSet<&String> = e.ids.iter().collect();
                let copies: Vec<String> = self.pairs("SELECT uuid, kept FROM copies").into_iter().filter(|(_, kept)| ids.contains(kept)).map(|(u, _)| u).collect();
                events::rename(&self.names(), &[e.ids.clone(), copies].concat(), name)?;
                Reply::Json(200, json!({"name": name}))
            }
            (_, ["api", "tags", action @ ("add" | "remove" | "rename" | "delete" | "restore")]) => match self.change_tags(action, &body)? {
                Some(Ok(v)) => Reply::Json(200, v),
                Some(Err(e)) => Reply::Json(200, json!({"error": e})),
                None => bad("問題格式不對"),
            },
            ("/api/ask", _) => match body["question"].as_str().map(str::trim) {
                None => bad("問題格式不對"),
                Some(q) if q.is_empty() || q.chars().count() > 200 => bad("問題要在 1 到 200 個字之間"),
                Some(q) => Reply::Json(200, self.app.answer(q)?),
            },
            _ => missing("找不到"),
        })
    }

    fn names(&self) -> PathBuf {
        self.app.near("event_names.json")
    }

    /// 舊版程式建的資料庫可能沒有這張表，當成空的。
    fn pairs(&self, sql: &str) -> Vec<(String, String)> {
        let read = || -> rusqlite::Result<Vec<_>> { self.app.connect()?.prepare(sql)?.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?.collect() };
        read().unwrap_or_default()
    }

    /// 上次匯入時選的資料夾，給畫面預先填好。
    fn source(&self) -> (Value, Value) {
        let rows = if self.app.db.exists() { self.pairs("SELECT kind, value FROM source") } else { vec![] };
        let of = |kind: &str| json!(rows.iter().filter(|(k, _)| k == kind).map(|(_, v)| v).collect::<Vec<_>>());
        (of("folder"), of("exclude"))
    }

    fn event(&self, id: &str) -> Result<Option<events::Event>, Fail> {
        if !self.app.db.exists() {
            return Ok(None);
        }
        Ok(events::find(events::load(&self.app.connect()?, &self.names())?, id))
    }

    /// 地圖要的資料：每個縣市幾筆、去過哪些景點。
    fn places(&self) -> Result<Value, Fail> {
        let con = self.app.connect()?;
        let counties: HashMap<String, i64> = con.prepare("SELECT region, COUNT(*) FROM photos WHERE region IS NOT NULL GROUP BY region")?
            .query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?.collect::<Result<_, _>>()?;
        let (abroad, unknown): (Option<i64>, Option<i64>) =
            con.query_row("SELECT SUM(latitude IS NOT NULL AND region IS NULL), SUM(latitude IS NULL) FROM photos", [], |r| Ok((r.get(0)?, r.get(1)?)))?;
        // 景點算在哪個縣市，看那裡的照片多數在哪
        let region: HashMap<String, String> = con.prepare("SELECT name, region FROM (SELECT name, region, COUNT(*) AS n FROM visits JOIN photos USING (uuid)
            WHERE region IS NOT NULL GROUP BY name, region) GROUP BY name HAVING n = MAX(n)")?.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?.collect::<Result<_, _>>()?;
        let places: Vec<Value> = con.prepare("SELECT name, places.latitude, places.longitude, COUNT(*), COUNT(DISTINCT date(taken_at)), date(MIN(taken_at)), date(MAX(taken_at))
            FROM visits JOIN places USING (name) JOIN photos USING (uuid) GROUP BY name ORDER BY COUNT(*) DESC")?.query_map([], |r| {
            let (name, day): (String, _) = (r.get(0)?, |i| r.get::<_, Option<String>>(i).map(Option::unwrap_or_default));
            Ok(json!({"name": name, "lat": r.get::<_, f64>(1)?, "lon": r.get::<_, f64>(2)?, "n": r.get::<_, i64>(3)?, "days": r.get::<_, i64>(4)?,
                "first": day(5)?, "last": day(6)?, "region": region.get(&name)}))
        })?.collect::<Result<_, _>>()?;
        Ok(json!({"counties": counties, "abroad": abroad.unwrap_or(0), "unknown": unknown.unwrap_or(0), "places": places}))
    }

    fn photos_at(&self, name: &str) -> Result<Value, Fail> {
        let con = self.app.connect()?;
        let rows: Vec<(String, Vec<Value>)> = con.prepare("SELECT uuid, filename, taken_at FROM visits JOIN photos USING (uuid) WHERE name = ? ORDER BY taken_at NULLS LAST")?
            .query_map([name], |r| Ok((r.get(0)?, vec![json!(r.get::<_, String>(1)?), json!(r.get::<_, Option<String>>(2)?)])))?.collect::<Result<_, _>>()?;
        let (ids, rows): (HashSet<String>, Vec<Vec<Value>>) = rows.into_iter().unzip();
        Ok(json!({"kind": "gallery", "more": rows.len() > 500, "items": self.app.gallery(&rows[..rows.len().min(500)], Some(&ids))?}))
    }

    /// 所有標籤和張數，還有改過名或刪除過的自動標籤。
    fn tag_list(&self) -> Result<Value, Fail> {
        if !self.app.db.exists() {
            return Ok(json!({"tags": [], "renames": []}));
        }
        let (tagged, mut count) = (self.app.tagged()?, HashMap::<&String, usize>::new());
        tagged.values().flatten().for_each(|t| *count.entry(t).or_default() += 1);
        let mut count: Vec<_> = count.into_iter().collect();
        count.sort_by(|a, b| b.1.cmp(&a.1).then(a.0.cmp(b.0)));
        let renames: Vec<Value> = tags::store(&self.app.near("tags.db"))?.prepare("SELECT old, new FROM renames ORDER BY old")?
            .query_map([], |r| Ok(json!({"old": r.get::<_, String>(0)?, "new": r.get::<_, Option<String>>(1)?})))?.collect::<Result<_, _>>()?;
        Ok(json!({"tags": count.iter().map(|(n, c)| json!({"name": n, "count": c})).collect::<Vec<_>>(), "renames": renames}))
    }

    /// 貼、移除、改名、刪除標籤。None 是要求的格式不對，Err 是要顯示在畫面上的訊息。
    fn change_tags(&self, action: &str, body: &Value) -> Result<Option<Result<Value, String>>, Fail> {
        let con = self.app.connect()?;
        let mut mine = tags::store(&self.app.near("tags.db"))?;
        let mine = mine.transaction()?; // 中途出錯就全部不算
        let before = tags::load(&con, &mine)?;
        let done = if action == "add" || action == "remove" {
            let (Some(ids), Some(text)) = (strings(&body["ids"]), body["tags"].as_str()) else { return Ok(None) };
            let names = match tags::split(text) { Ok(n) => n, Err(e) => return Ok(Some(Err(e))) };
            let known: HashSet<String> = con.prepare("SELECT uuid FROM photos WHERE is_video = 0")?.query_map([], |r| r.get(0))?.collect::<Result<_, _>>()?;
            let (mut seen, add) = (HashSet::new(), action == "add");
            // 只記真的有改變的，否則移除本來就沒有的標籤，會讓它以後都不自動貼
            let changed: Vec<(String, String)> = ids.iter().filter(|u| known.contains(*u) && seen.insert(*u))
                .flat_map(|u| names.iter().filter(|n| before.get(u).is_some_and(|t| t.contains(*n)) != add).map(|n| (u.clone(), n.clone()))).collect();
            tags::mark(&mine, &changed, add)?;
            json!({"changed": changed.iter().map(|(u, _)| u).collect::<HashSet<_>>().len(), "tags": names})
        } else {
            let Some(old) = body["name"].as_str() else { return Ok(None) };
            let have: HashSet<&String> = before.values().flatten().collect();
            if action == "restore" {
                mine.execute("DELETE FROM renames WHERE old = ?", [old])?;
                json!({"ok": true})
            } else if !have.contains(&old.to_string()) {
                return Ok(Some(Err(format!("找不到標籤 #{old}，請重新整理"))));
            } else if action == "delete" {
                tags::delete(&mine, old)?;
                json!({"ok": true})
            } else {
                let Some(text) = body["new"].as_str() else { return Ok(None) };
                let names = match tags::split(text) { Ok(n) => n, Err(e) => return Ok(Some(Err(e))) };
                if names.len() > 1 {
                    return Ok(Some(Err("一次只能改成一個名稱".into())));
                }
                if names[0] == old {
                    return Ok(Some(Err("名稱沒有變".into())));
                }
                if have.contains(&names[0]) && body["merge"] != true {
                    return Ok(Some(Ok(json!({"merge": names[0]}))));
                }
                tags::rename(&con, &mine, old, &names[0])?;
                json!({"ok": true, "name": names[0]})
            }
        };
        mine.commit()?;
        Ok(Some(Ok(done)))
    }

    fn thumb(&self, id: &str, size: u32) -> Result<Vec<u8>, Fail> {
        let key = (id.to_string(), size);
        let cache = || self.thumbs.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(x) = cache().get(&key) {
            return Ok(x.clone());
        }
        let data = thumbnail(&self.app.path_of(id).ok_or("找不到")?, size)?;
        let mut cache = cache();
        if cache.len() >= 600 {
            cache.clear();
        }
        cache.insert(key, data.clone());
        Ok(data)
    }

    /// 選資料夾的視窗要由本機程式開，瀏覽器為了安全不會把完整路徑告訴網頁。按取消時 folder 是空字串。
    fn pick(&self) -> Value {
        let Ok(_guard) = self.picking.try_lock() else { return json!({"error": "選資料夾的視窗已經開著，可能被其他視窗蓋住"}) };
        #[cfg(windows)]
        return json!({"folder": rfd::FileDialog::new().set_title("選擇照片資料夾").pick_folder().map(|p| p.to_string_lossy().into_owned()).unwrap_or_default()});
        #[cfg(not(windows))]
        json!({"error": "開不了選資料夾的視窗，請直接貼上路徑"})
    }

    fn status(&self) -> Result<Value, Fail> {
        let ready = self.app.db.exists();
        type Counts = (Option<i64>, Option<i64>, Option<String>, Option<String>);
        let (photos, videos, first, last): Counts = if ready {
            self.app.connect()?.query_row("SELECT SUM(is_video = 0), SUM(is_video = 1), MIN(taken_at), MAX(taken_at) FROM photos", [], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?))).optional()?.unwrap_or_default()
        } else {
            Default::default()
        };
        let reply = ureq::get(&format!("{}/v1/models", self.app.model_url)).timeout(std::time::Duration::from_secs(2)).call();
        // 載入時，llama-server 先是連不上，接著回 503
        let busy = matches!(reply, Err(ureq::Error::Status(503, _)));
        let model = reply.ok().and_then(|r| r.into_json::<Value>().ok()).map(|v| v["data"][0]["id"].clone()).filter(|v| !v.is_null());
        let running = self.model.lock().unwrap_or_else(|e| e.into_inner()).as_mut().map(|c| matches!(c.try_wait(), Ok(None)));
        let state = match (&model, running) {
            (Some(_), _) => None,
            (None, Some(false)) if !busy => Some("failed"),
            (None, Some(true)) => Some("loading"),
            _ => busy.then_some("loading"),
        };
        let day = |x: Option<String>| x.unwrap_or_default().chars().take(10).collect::<String>();
        Ok(json!({"ready": ready, "photos": photos.unwrap_or(0), "videos": videos.unwrap_or(0), "first": day(first), "last": day(last), "model": model, "model_state": state,
            "basic": model.is_none() && !self.app.has_model()}))
    }
}

/// 有模型檔就啟動 2B。8000 埠已經有程式在用時，沿用那一個。沒有模型檔是基本版，不啟動。
fn start_model(app: &App) -> Result<Option<Child>, Fail> {
    let exe = app.near("llama.cpp").join(format!("llama-server{}", std::env::consts::EXE_SUFFIX));
    if !app.has_model() || !exe.exists() {
        return Ok(None);
    }
    if std::net::TcpStream::connect_timeout(&([127, 0, 0, 1], 8000).into(), std::time::Duration::from_secs(1)).is_ok() {
        println!("2B 模型已經開著，直接使用");
        return Ok(None);
    }
    // 讓系統在這個程式結束時一起關掉模型，直接關視窗也有效
    #[cfg(windows)]
    {
        let job = win32job::Job::create_with_limit_info(win32job::ExtendedLimitInfo::new().limit_kill_on_job_close())?;
        job.assign_current_process()?;
        std::mem::forget(job); // 留到程式結束
    }
    let child = Command::new(exe).arg("-m").arg(app.model_file())
        .args("--alias photo-sql-v5-q8 --host 127.0.0.1 --port 8000 -ngl 99 -c 2048 -np 1 --jinja".split(' '))
        .stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null()).spawn()?;
    println!("正在啟動 2B 模型，關閉這個視窗時會一起關掉");
    Ok(Some(child))
}

pub fn run(db: PathBuf, port: u16, model_url: String, open: bool) -> Result<(), Fail> {
    let server = Arc::new(Server::http(("127.0.0.1", port)).map_err(|e| format!("{port} 埠打不開，可能已經開著另一個「照片查詢」，請先關掉它：{e}"))?);
    let app = App::new(db, model_url);
    let model = start_model(&app).unwrap_or_else(|e| {
        println!("2B 模型啟動失敗，只用分類器回答：{e}");
        None
    });
    let site = Arc::new(Site {
        app,
        port,
        importer: Arc::new(Importer { state: Mutex::new((json!({"state": "idle", "done": 0, "total": 0, "message": ""}), None)) }),
        model: Mutex::new(model),
        thumbs: Default::default(),
        picking: Default::default(),
    });
    let address = format!("http://127.0.0.1:{port}");
    println!("查照片：{address}");
    let threads: Vec<_> = (0..THREADS).map(|_| {
        let (server, site) = (server.clone(), site.clone());
        std::thread::spawn(move || loop {
            if let Ok(r) = server.recv() {
                // 一張壞照片讓解碼套件當掉時，只影響那一次要求
                let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| site.handle(r)));
            }
        })
    }).collect();
    if open {
        let (cmd, args): (&str, &[&str]) = if cfg!(windows) { ("cmd", &["/C", "start", ""]) } else if cfg!(target_os = "macos") { ("open", &[]) } else { ("xdg-open", &[]) };
        let _ = Command::new(cmd).args(args).arg(&address).spawn();
    }
    threads.into_iter().for_each(|t| { let _ = t.join(); });
    Ok(())
}
