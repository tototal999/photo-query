//! 回答問題：標籤、時段先用固定規則篩，再由分類器或 2B 模型產生 SQL。app.py 的移植。
use crate::{photo, router::Router, tags};
use fancy_regex::{Captures, Regex};
use rusqlite::hooks::{AuthAction, AuthContext, Authorization};
use rusqlite::{Connection, OpenFlags, types::ValueRef};
use serde_json::{Map, Value, json};
use std::collections::HashSet;
use std::error::Error;
use std::path::PathBuf;
use std::sync::{Arc, LazyLock, Mutex};
use std::time::{Duration, Instant, SystemTime};

pub type Fail = Box<dyn Error>;
type Ids = HashSet<String>;
const MAX_ROWS: usize = 500;

pub struct App {
    pub db: PathBuf,
    pub model_url: String,
    router: Mutex<Option<(SystemTime, Arc<Router>)>>,
}

macro_rules! regex {
    ($name:ident, $pattern:expr) => {
        static $name: LazyLock<Regex> = LazyLock::new(|| Regex::new($pattern).unwrap());
    };
}

// 模型訓練後仍會答錯的兩種問題，在這裡擋下來，不顯示錯的數字
regex!(MOVING_HOLIDAY, r"中秋(?![天季意])|端午|母親節|除夕|春節|農曆|大年初|(?<![拍去錄看照])過年(?![輕紀糕底終貨])|元宵|七夕|清明(?!上河)|重陽節|中元節|冬至|感恩節|復活節");
regex!(FULL_DATE, r"[\d一二三四五六七八九十]+\s*(?:月\s*[\d一二三四五六七八九十]+\s*[日號]|/\s*\d+)");
regex!(SHIFEN, r"(?<![點時\d二三四五六七八九])十分(?![鐘之\d一二三四五六七八九])");
regex!(SHIFEN_SURE, r"[在去到]十分(?![鐘之])|十分(?:拍|錄|的照片|的影片|老街|瀑布)"); // 「十分好看」不是地名
regex!(SHIFEN_SQL, r"LIKE '%十分(?:老街|大?瀑布|車站|風景區|吊橋|崠步道)?%'");
// 模型常把時段算錯，例如把「上午」當成週一到週五，所以由這裡篩選，問句拿掉時段再往下問
const HOURS: [(&str, u32, u32); 6] = [("凌晨", 0, 4), ("早上", 5, 11), ("上午", 5, 11), ("中午", 12, 12), ("下午", 13, 17), ("晚上", 18, 23)];
regex!(HOUR_WORD, r"在?(凌晨|早上|上午|中午|下午|晚上)(?!茶)(?:的?時候|的?時段)?");
regex!(CLOCK, r"[\d一二兩三四五六七八九十]\s*(?:點|時(?![候段間])|[:：]\s*\d)"); // 有寫幾點的，模型答得對
regex!(NOT_HOUR, "除了|以外|之外|不是");
regex!(TIME_RANK, r"(?i)\bGROUP BY (\w+\([^()]*\)|\w+)(?=\s+ORDER BY\b[^;]*\bLIMIT\b)");
regex!(OLDEST, r"ORDER BY taken_at(?: ASC)?(?=\s*(?:LIMIT\b|;|$))");
regex!(COUNT_SQL, r"(?is)^SELECT COUNT\(\*\)(?: AS \w+)? FROM photos((?: WHERE .+?)?)\s*;?\s*$");
regex!(COMPLEX, r"(?i)\b(?:GROUP|ORDER|LIMIT|UNION)\b");
regex!(THINK, r"(?s)^\s*<think>.*?</think>");
regex!(FENCE, r"(?s)```(?:\w+)?\s*(.*?)(?:```|$)");
regex!(SELECT, r"(?is)\b(?:SELECT|WITH)\b[^;]*;?");

fn has(re: &Regex, text: &str) -> bool {
    re.is_match(text).unwrap_or(false)
}

/// 從模型的回答取出 SQL。
fn extract(text: &str) -> Option<String> {
    let text = THINK.replace_all(text, "").trim().to_string();
    let fence = FENCE.captures(&text).ok()?;
    let body = fence.as_ref().map_or(text.as_str(), |m| m.get(1).unwrap().as_str());
    Some(SELECT.find(body).ok()??.as_str().trim().to_string())
}

/// 問哪一年、哪個月或哪一天最多時，沒有拍攝時間的照片不參加排名，否則會答出空白。
fn rank_dated(sql: &str) -> String {
    let Some(m) = TIME_RANK.captures(sql).unwrap_or(None) else { return sql.into() };
    let (col, end) = (&m[1], m.get(0).unwrap().end());
    let alias = Regex::new(&format!(r"(?i)\btaken_at\) AS {}\b", fancy_regex::escape(col))).unwrap();
    if !col.contains("taken_at") && !has(&alias, sql) {
        return sql.into();
    }
    format!("{} HAVING {col} IS NOT NULL{}", &sql[..end], &sql[end..])
}

/// 問的是「十分」這個地方，SQL 卻沒有用它當條件。
fn missed_shifen(question: &str, sql: &str) -> bool {
    if sql.contains("UNSUPPORTED") {
        return has(&SHIFEN_SURE, question) && !question.contains("十分鐘");
    }
    has(&SHIFEN, question) && !has(&SHIFEN_SQL, sql)
}

/// 回傳 (拿掉時段的問句, 時段清單)。
fn split_hours(question: &str) -> (String, Vec<String>) {
    let mut words: Vec<String> = vec![];
    let rest = HOUR_WORD.replace_all(question, |m: &Captures| {
        if !words.contains(&m[1].to_string()) {
            words.push(m[1].to_string());
        }
        ""
    }).trim().to_string();
    if words.is_empty() || has(&CLOCK, question) {
        return (question.into(), vec![]);
    }
    let rest = rest.strip_prefix('的').unwrap_or(&rest);
    (if tags::list_all(rest) { "列出所有照片" } else { rest }.into(), words)
}

/// 模型的 SQL 只能讀 photos，看不到檔案路徑，也不能寫入。
fn only_photos(c: AuthContext) -> Authorization {
    match c.action {
        AuthAction::Select | AuthAction::Function { .. } | AuthAction::Read { table_name: "photos", .. } => Authorization::Allow,
        _ => Authorization::Deny,
    }
}

fn message(e: rusqlite::Error) -> String {
    match e {
        rusqlite::Error::SqliteFailure(_, Some(m)) => m,
        rusqlite::Error::SqlInputError { msg, .. } => msg,
        e => e.to_string(),
    }
}

fn merge(a: Map<String, Value>, b: Value) -> Value {
    let mut a = a;
    if let Value::Object(b) = b {
        a.extend(b);
    }
    Value::Object(a)
}

impl App {
    pub fn new(db: PathBuf, model_url: String) -> Self {
        App { db, model_url, router: Mutex::new(None) }
    }

    /// 唯讀開啟，用完就關。沒關的話，Windows 不能在匯入後換上新資料庫。
    pub fn connect(&self) -> rusqlite::Result<Connection> {
        Connection::open_with_flags(&self.db, OpenFlags::SQLITE_OPEN_READ_ONLY)
    }

    pub fn near(&self, name: &str) -> PathBuf {
        self.db.with_file_name(name)
    }

    /// 選配的模型檔，沒有就是基本版。
    pub fn has_model(&self) -> bool {
        self.model_file().exists()
    }

    pub fn model_file(&self) -> PathBuf {
        self.near("models").join("photo-sql-v5-q8_0.gguf")
    }

    /// 有 ids 時只查這些照片。回傳 (欄位, 資料)，最多 MAX_ROWS + 1 筆。
    fn query(&self, sql: &str, ids: Option<&Ids>) -> rusqlite::Result<(Vec<String>, Vec<Vec<Value>>)> {
        let con = self.connect()?;
        if let Some(ids) = ids {
            // 同名的暫存表會蓋過原本的 photos，SQL 不用改
            con.execute("CREATE TEMP TABLE photos AS SELECT * FROM main.photos WHERE 0", [])?;
            let tx = con.unchecked_transaction()?; // 一次寫入，不然每張照片各算一次交易，很慢
            for u in ids {
                tx.prepare_cached("INSERT INTO temp.photos SELECT * FROM main.photos WHERE uuid = ?")?.execute([u])?;
            }
            tx.commit()?;
        }
        let end = Instant::now() + Duration::from_secs(5);
        con.authorizer(Some(only_photos));
        con.progress_handler(10000, Some(move || Instant::now() > end));
        let mut stmt = con.prepare(sql)?;
        let cols: Vec<String> = stmt.column_names().iter().map(|c| c.to_string()).collect();
        let (mut rows, mut out) = (stmt.query([])?, vec![]);
        while out.len() <= MAX_ROWS {
            let Some(r) = rows.next()? else { break };
            out.push((0..cols.len()).map(|i| Ok(match r.get_ref(i)? {
                ValueRef::Null | ValueRef::Blob(_) => Value::Null,
                ValueRef::Integer(x) => json!(x),
                ValueRef::Real(x) => json!(x),
                ValueRef::Text(x) => json!(String::from_utf8_lossy(x)),
            })).collect::<rusqlite::Result<_>>()?);
        }
        Ok((cols, out))
    }

    pub fn tagged(&self) -> rusqlite::Result<tags::Tagged> {
        tags::load(&self.connect()?, &tags::store(&self.near("tags.db"))?)
    }

    /// 列出符合的照片，每筆的欄位依序是 uuid, filename, taken_at, region, city, place_name, is_video。
    fn items(rows: Vec<Vec<Value>>, tagged: &tags::Tagged) -> Vec<Value> {
        rows.into_iter().map(|r| {
            let text = |i: usize| r[i].as_str().unwrap_or("");
            let mut place = [text(3), text(4)].into_iter().filter(|x| !x.is_empty()).collect::<Vec<_>>().join(" ");
            if !text(5).is_empty() {
                place += &format!("（{}）", text(5));
            }
            let empty = Default::default();
            json!({"id": r[0], "name": r[1], "taken": r[2], "video": r[6] == 1, "tags": tagged.get(text(0)).unwrap_or(&empty), "where": place})
        }).collect()
    }

    /// 列出全部符合的照片，不限張數。condition 和 order 只能用程式裡寫死的字。
    pub fn photos_where(&self, condition: &str, order: &str, ids: Option<&Ids>) -> Result<Vec<Value>, Fail> {
        let con = self.connect()?;
        let mut stmt = con.prepare(&format!("SELECT uuid, filename, taken_at, region, city, place_name, is_video FROM photos JOIN files USING (uuid)
            WHERE is_video = 0 AND {condition} ORDER BY {order}"))?;
        let rows = stmt.query_map([], photo_row)?.filter(|r| r.as_ref().is_err() || ids.is_none_or(|ids| ids.contains(r.as_ref().unwrap()[0].as_str().unwrap_or("")))).collect::<Result<_, _>>()?;
        Ok(Self::items(rows, &self.tagged()?))
    }

    /// rows 是 (檔名, 拍攝時間)。不同資料夾可能有同名同時間的檔案，各列一次就好。
    pub fn gallery(&self, rows: &[Vec<Value>], ids: Option<&Ids>) -> Result<Vec<Value>, Fail> {
        let (con, mut seen, mut out) = (self.connect()?, HashSet::new(), vec![]);
        let mut stmt = con.prepare("SELECT uuid, filename, taken_at, region, city, place_name, is_video FROM photos WHERE filename IS ? AND taken_at IS ?")?;
        for r in rows.iter().filter(|r| seen.insert((r[0].as_str(), r[1].as_str()))) {
            for x in stmt.query_map([r[0].as_str(), r[1].as_str()], photo_row)? {
                let x = x?;
                if ids.is_none_or(|ids| ids.contains(x[0].as_str().unwrap_or(""))) {
                    out.push(x);
                }
            }
        }
        Ok(Self::items(out, &self.tagged()?))
    }

    /// 數張數的 SQL 改成列出它數到的那些照片，條件不變。看不懂的寫法就不列。
    fn counted(&self, sql: &str, ids: Option<&Ids>) -> Result<Value, Fail> {
        let Some(m) = COUNT_SQL.captures(sql)? else { return Ok(json!({})) };
        if has(&COMPLEX, &m[1]) {
            return Ok(json!({}));
        }
        let (_, mut rows) = self.query(&format!("SELECT uuid, filename, taken_at, region, city, place_name, is_video FROM photos{} ORDER BY taken_at NULLS LAST, filename", &m[1]), ids)?;
        let more = rows.len() > MAX_ROWS;
        rows.truncate(MAX_ROWS);
        Ok(json!({"more": more, "items": Self::items(rows, &self.tagged()?)}))
    }

    /// 地名清單來自資料庫，所以重新匯入後（檔案時間改變）要重建。
    fn router(&self) -> Result<Arc<Router>, Fail> {
        let time = self.db.metadata()?.modified()?;
        let mut slot = self.router.lock().unwrap_or_else(|e| e.into_inner());
        if let Some((t, r)) = &*slot && *t == time {
            return Ok(r.clone());
        }
        let r = Arc::new(Router::new(&self.connect()?, &self.db)?);
        *slot = Some((time, r.clone()));
        Ok(r)
    }

    /// 問 2B 模型。連不到是 None。
    fn model(&self, question: &str) -> Option<String> {
        let body = json!({"model": "local", "temperature": 0, "max_tokens": 300,
            "messages": [{"role": "system", "content": include_str!("../../system_prompt.txt").trim()}, {"role": "user", "content": question}],
            "chat_template_kwargs": {"enable_thinking": false}});
        let r = ureq::post(&format!("{}/v1/chat/completions", self.model_url)).timeout(Duration::from_secs(300)).send_json(body).ok()?;
        Some(r.into_json::<Value>().ok()?["choices"][0]["message"]["content"].as_str()?.to_string())
    }

    pub fn answer(&self, question: &str) -> Result<Value, Fail> {
        if !self.db.exists() {
            return Ok(json!({"kind": "empty"}));
        }
        if question.contains(['#', '＃']) { self.answer_tags(question) } else { self.answer_question(question, None) }
    }

    /// 先用標籤篩出照片，剩下的問句再照原本的流程回答。
    fn answer_tags(&self, question: &str) -> Result<Value, Fail> {
        let tagged = self.tagged()?;
        let known: HashSet<String> = tagged.values().flatten().cloned().collect();
        let (names, without, rest) = tags::parse(question, &known, &self.router()?.place_re);
        let missing: Vec<&String> = names.iter().chain(&without).filter(|n| !known.contains(*n)).collect();
        if !missing.is_empty() || (names.is_empty() && without.is_empty()) {
            let mut known: Vec<&String> = known.iter().collect();
            known.sort();
            return Ok(json!({"kind": "notag", "missing": missing, "known": known}));
        }
        // 只有排除時，沒貼過標籤的照片也要算
        let empty = Default::default();
        let ids: Ids = self.connect()?.prepare("SELECT uuid FROM photos WHERE is_video = 0")?.query_map([], |r| r.get::<_, String>(0))?.collect::<Result<Vec<_>, _>>()?
            .into_iter().filter(|u| {
                let t = tagged.get(u).unwrap_or(&empty);
                names.iter().all(|n| t.contains(n)) && !without.iter().any(|n| t.contains(n))
            }).collect();
        let used = json!({"tags": names, "without": without});
        let with = |r: Value| merge(r.as_object().cloned().unwrap_or_default(), used.clone());
        if rest.is_empty() {
            return Ok(with(json!({"kind": "gallery", "more": false, "items": self.photos_where("1", "taken_at NULLS LAST, path", Some(&ids))?})));
        }
        if rest.contains("影片") {
            return Ok(with(json!({"kind": "unsupported", "reason": "標籤只貼在照片上，影片沒有標籤。"})));
        }
        let mut r = with(self.answer_question(&rest, Some(ids))?);
        r["rest"] = json!(rest);
        Ok(r)
    }

    fn answer_question(&self, question: &str, mut ids: Option<Ids>) -> Result<Value, Fail> {
        // 每年日期不同的節日。問句已經寫出幾月幾日就不用擋
        if let Some(m) = MOVING_HOLIDAY.find(question)?.filter(|_| !has(&FULL_DATE, question)) {
            return Ok(json!({"kind": "unsupported", "reason": format!("「{}」每年的日期不同，資料庫沒有對照。請改問日期，例如「2023年9月29日拍了幾張照片」。", m.as_str())}));
        }
        let (question, words) = split_hours(question);
        let mut out = Map::from_iter([("by".to_string(), json!("分類器"))]);
        if let Some(word) = words.first() {
            if words.len() > 1 || has(&NOT_HOUR, &question) {
                return Ok(json!({"kind": "unsupported", "reason": format!("一次只能問一個時段，例如「{word}拍了幾張照片」。")}));
            }
            let (_, first, last) = HOURS.into_iter().find(|h| h.0 == word).ok_or("沒有這個時段")?;
            let found: Ids = self.connect()?.prepare("SELECT uuid FROM photos WHERE CAST(substr(taken_at, 12, 2) AS INTEGER) BETWEEN ? AND ?")?
                .query_map([first, last], |r| r.get(0))?.collect::<Result<_, _>>()?;
            ids = Some(match ids { Some(x) => x.intersection(&found).cloned().collect(), None => found });
            out.insert("hours".into(), json!(format!("{word}（{first}:00 到 {last}:59）")));
        }
        let ids = ids.as_ref();
        let sql = match self.router()?.explain(&question).sql {
            Some(sql) => sql,
            None => {
                let start = Instant::now();
                let Some(text) = self.model(&question) else { return Ok(json!({"kind": if self.has_model() { "offline" } else { "unsure" }})) };
                out.insert("by".into(), json!("模型"));
                out.insert("seconds".into(), json!((start.elapsed().as_secs_f64() * 10.0).round() / 10.0));
                let Some(sql) = extract(&text) else { return Ok(merge(out, json!({"kind": "error", "sql": text, "error": "模型沒有產生 SQL"}))) };
                sql
            }
        };
        // SQLite 由早到晚排序時，沒有時間的會排最前面，改成排最後，否則「最早的照片」會答錯
        let sql = rank_dated(&OLDEST.replace_all(&sql, "ORDER BY taken_at NULLS LAST"));
        out.insert("sql".into(), json!(sql));
        let (cols, mut rows) = match self.query(&sql, ids) {
            Ok(x) => x,
            Err(e) => return Ok(merge(out, json!({"kind": "error", "error": message(e)}))),
        };
        out.insert("more".into(), json!(rows.len() > MAX_ROWS));
        rows.truncate(MAX_ROWS);
        if missed_shifen(&question, &sql) {
            return Ok(merge(out, json!({"kind": "check", "place": "十分", "error": "模型沒有把「十分」當成地名，算出來的答案不對，所以不顯示。"})));
        }
        if rows == [[json!("UNSUPPORTED")]] {
            return Ok(merge(out, json!({"kind": "unsupported"})));
        }
        if cols == ["filename", "taken_at"] {
            return Ok(merge(out, json!({"kind": "gallery", "items": self.gallery(&rows, ids)?})));
        }
        if rows.len() == 1 && cols.len() == 1 {
            let (video, photo) = (sql.contains("is_video = 1"), sql.contains("is_video = 0"));
            let unit = if video && !photo { "支影片" } else if photo && !video { "張照片" } else { "" };
            let Value::Object(out) = merge(out, self.counted(&sql, ids)?) else { unreachable!() };
            return Ok(merge(out, json!({"kind": "number", "value": rows[0][0], "unit": unit})));
        }
        Ok(merge(out, json!({"kind": "table", "columns": cols, "rows": rows})))
    }

    pub fn path_of(&self, uuid: &str) -> Option<PathBuf> {
        let path: String = self.connect().ok()?.query_row("SELECT path FROM files WHERE uuid = ?", [uuid], |r| r.get(0)).ok()?;
        Some(path.into())
    }
}

fn photo_row(r: &rusqlite::Row) -> rusqlite::Result<Vec<Value>> {
    let mut out = (0..6).map(|i| Ok(json!(r.get::<_, Option<String>>(i)?))).collect::<rusqlite::Result<Vec<_>>>()?;
    out.push(json!(r.get::<_, i64>(6)?));
    Ok(out)
}

/// 縮圖，JPEG 格式。
pub fn thumbnail(path: &std::path::Path, size: u32) -> Result<Vec<u8>, Fail> {
    let data = std::fs::read(path)?;
    let mut im = match photo::decode_heic(&data) {
        Some(im) => image::DynamicImage::ImageRgb8(im?),
        None => {
            let mut im = image::load_from_memory(&data)?;
            im.apply_orientation(image::metadata::Orientation::from_exif(photo::orientation(&data)).unwrap_or(image::metadata::Orientation::NoTransforms));
            im
        }
    };
    if im.width() > size || im.height() > size {
        im = im.resize(size, size, image::imageops::FilterType::CatmullRom);
    }
    let mut out = vec![];
    im.to_rgb8().write_with_encoder(image::codecs::jpeg::JpegEncoder::new_with_quality(&mut out, 82))?;
    Ok(out)
}
