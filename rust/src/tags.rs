//! 照片標籤：匯入時自動貼的規則，使用者手動貼的標籤，和問句裡的 #。tags.py 的移植。
//! 自動貼的放在 photos.db 的 auto_tags，手動貼的、移除的、改過的名稱放在 tags.db。
use chrono::{Datelike, NaiveDate, NaiveDateTime};
use fancy_regex::{Captures, Regex};
use rusqlite::{Connection, params};
use std::collections::{BTreeSet, HashMap, HashSet};
use std::error::Error;
use std::path::{Path, PathBuf};
use std::sync::LazyLock;

const SCREENSHOT: &str = "截圖";
const MAX_LENGTH: usize = 20;

// 1990 到 2050 年的農曆，每年一筆「正月初一的國曆月日:第幾個月後面是閏月（0 是沒有）:每個月是大月（1，30 天）還是小月（0，29 天）」
const LUNAR_FIRST: i32 = 1990;
const LUNAR: &str = "
    0127:5:0100100101111 0215:0:010010010111 0204:0:011001001011 0123:3:0110101001010
    0210:0:111010100101 0131:8:0110101100101 0219:0:010110101100 0207:0:101010110110
    0128:5:1001001101101 0216:0:100100101110 0205:0:110010010110 0124:4:1101010010101
    0212:0:110101001010 0201:0:110110100101 0122:2:0101101010101 0209:0:010101101010
    0129:7:1010101011011 0218:0:001001011101 0207:0:100100101101 0126:5:1100100101011
    0214:0:101010010101 0203:0:101101001010 0123:4:1011010101010 0210:0:101011010101
    0131:9:0101010110101 0219:0:010010111010 0208:0:101001011011 0128:6:0101001010111
    0216:0:010100101011 0205:0:101010010011 0125:4:0111010010101 0212:0:011010101010
    0201:0:101011010101 0122:2:0100110110101 0210:0:010010110110 0129:6:1010010101110
    0217:0:101001001110 0206:0:110100100110 0126:5:1110100100110 0213:0:110101010011
    0203:0:010110101010 0123:3:0110101101010 0211:0:100101101101 0131:11:0100101011101
    0219:0:010010101101 0208:0:101001001101 0128:6:1101001001011 0215:0:110100100101
    0204:0:110101010010 0124:5:1101101010100 0212:0:101101011010 0201:0:010101101101
    0122:2:0100101011011 0210:0:010010011011 0130:7:1010010010111 0217:0:101001001011
    0206:0:101010100101 0126:5:1011010100101 0214:0:011011010010 0202:0:101011011010
    0123:3:0101010110110";

/// 回傳 (農曆月, 日, 這個月有幾天)。閏月和超出 1990 到 2050 年的回傳 None。
fn lunar(day: NaiveDate) -> Option<(u32, u32, u32)> {
    let years: Vec<&str> = LUNAR.split_whitespace().collect();
    for year in [day.year(), day.year() - 1] {
        let Some(row) = usize::try_from(year - LUNAR_FIRST).ok().and_then(|i| years.get(i)) else { continue };
        let part: Vec<&str> = row.split(':').collect();
        let (start, leap): (u32, usize) = (part[0].parse().ok()?, part[1].parse().ok()?);
        let mut left = (day - NaiveDate::from_ymd_opt(year, start / 100, start % 100)?).num_days();
        if left < 0 {
            continue;
        }
        for (i, big) in part[2].chars().enumerate() {
            let size = if big == '1' { 30 } else { 29 };
            if left < size {
                if leap > 0 && i == leap {
                    return None;
                }
                return Some((if leap > 0 && i > leap { i } else { i + 1 } as u32, left as u32 + 1, size as u32));
            }
            left -= size;
        }
    }
    None
}

/// 把「慶生 #家人」拆成標籤名稱。
pub fn split(text: &str) -> Result<Vec<String>, String> {
    let mut names: Vec<String> = vec![];
    for n in text.split(|c: char| c.is_whitespace() || "#＃、,，".contains(c)).filter(|x| !x.is_empty()) {
        if n.chars().count() > MAX_LENGTH {
            return Err(format!("標籤最多 {MAX_LENGTH} 個字：{n}"));
        }
        if n.contains(['。', '？', '?', '！', '!', '=']) {
            return Err(format!("標籤不能有標點符號：{n}"));
        }
        if !names.iter().any(|x| x == n) {
            names.push(n.to_string());
        }
    }
    if names.is_empty() { Err("還沒有輸入標籤".into()) } else { Ok(names) }
}

struct Day {
    lunar: bool,
    year: Option<i32>,
    month: u32,
    day: u32,
}

fn parse_day(text: &str) -> Result<Day, String> {
    let re = Regex::new(r"^(農曆)?\s*(?:([0-9]{4})/)?([0-9]{1,2})/([0-9]{1,2})$").unwrap();
    let m = re.captures(text).unwrap().ok_or("日期要寫成 3/15、2025/10/5 或 農曆 8/15")?;
    let lunar = m.get(1).is_some();
    let year: Option<i32> = m.get(2).map(|y| y.as_str().parse().unwrap());
    if lunar && year.is_some() {
        return Err("農曆不能指定年份，請改寫國曆日期".into());
    }
    let (month, day) = (m[3].parse().unwrap(), m[4].parse().unwrap());
    // 2024 是閏年，2/29 也可以
    let ok = if lunar { (1..=12).contains(&month) && (1..=30).contains(&day) } else { NaiveDate::from_ymd_opt(year.unwrap_or(2024), month, day).is_some() };
    if ok { Ok(Day { lunar, year, month, day }) } else { Err("沒有這一天".into()) }
}

/// 標籤設定.txt 的內容。寫錯的那一行會指出來，不會默默略過。
#[derive(Default)]
pub struct Rules {
    days: Vec<(Day, Vec<String>)>,
    folders: Vec<(String, Vec<String>)>,
}

impl Rules {
    pub fn new(path: &Path) -> Result<Self, String> {
        let mut out = Rules::default();
        if !path.exists() {
            return Ok(out);
        }
        let file = path.file_name().unwrap_or_default().to_string_lossy();
        let text = std::fs::read_to_string(path).map_err(|_| format!("{file} 不是 UTF-8 編碼，請用記事本另存新檔，編碼選 UTF-8"))?;
        let mut section = "";
        for (i, line) in text.trim_start_matches('\u{feff}').lines().enumerate() {
            let line = line.trim();
            if line.is_empty() || line.starts_with("//") {
                continue;
            }
            if line == "[特定日子]" || line == "[資料夾名稱]" {
                section = line;
                continue;
            }
            out.add(section, line).map_err(|e| format!("{file} 第 {} 行「{line}」有問題：{e}", i + 1))?;
        }
        Ok(out)
    }

    fn add(&mut self, section: &str, line: &str) -> Result<(), String> {
        let (left, right) = line.rsplit_once('=').map(|(a, b)| (a.trim(), b)).filter(|(a, _)| !a.is_empty() && !section.is_empty())
            .ok_or("要寫成「3/15 = 慶生」或「資料夾名稱 = 標籤」")?;
        let names = split(right)?;
        if section == "[資料夾名稱]" {
            self.folders.push((left.to_lowercase(), names));
        } else {
            self.days.push((parse_day(left)?, names));
        }
        Ok(())
    }

    /// 一張照片該自動貼哪些標籤。paths 是同一張照片的所有路徑。
    pub fn tags(&self, taken: Option<NaiveDateTime>, paths: &[&PathBuf], screenshot: bool) -> BTreeSet<String> {
        let mut out = BTreeSet::new();
        if screenshot {
            out.insert(SCREENSHOT.to_string());
        }
        if let Some(t) = taken.map(|t| t.date()) {
            let old = lunar(t);
            for (d, names) in &self.days {
                let hit = if d.lunar {
                    // 小月沒有三十，寫 30 就算在二十九，例如除夕
                    old.is_some_and(|(m, day, size)| m == d.month && day == d.day.min(size))
                } else {
                    (t.month(), t.day()) == (d.month, d.day) && d.year.is_none_or(|y| y == t.year())
                };
                if hit {
                    out.extend(names.iter().cloned());
                }
            }
        }
        if !self.folders.is_empty() {
            let parts: HashSet<String> = paths.iter().filter_map(|p| p.parent()).flat_map(|p| p.iter()).map(|x| x.to_string_lossy().to_lowercase()).collect();
            for (folder, names) in &self.folders {
                if parts.contains(folder) {
                    out.extend(names.iter().cloned());
                }
            }
        }
        out
    }
}

/// 檔名、iPhone 寫在照片裡的註記，或 PNG 又沒有相機資訊。
pub fn is_screenshot(paths: &[&PathBuf], camera: bool, comment: &str) -> bool {
    static NAMED: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"(?i)screen[ _-]?shot|screen[ _-]?capture|螢幕截圖|螢幕擷取|屏幕截图|截圖|截屏").unwrap());
    paths.iter().any(|p| NAMED.is_match(&crate::photo::stem(p)).unwrap()) || comment.to_lowercase().contains("screenshot") || (crate::photo::suffix(paths[0]) == "png" && !camera)
}

/// 重複的照片只留一張，把其他張貼過的標籤帶過來。同一個標籤有貼有移除時，以最後一次的動作為準。
/// sources 是 [(留下的 uuid, 同一張照片的所有 uuid)]。
pub fn inherit(path: &Path, sources: &[(String, Vec<String>)]) -> Result<(), Box<dyn Error>> {
    let mut con = store(path)?;
    let con = con.transaction()?;
    let mut marks: HashMap<String, Vec<(String, i64, f64)>> = HashMap::new();
    {
        let mut stmt = con.prepare("SELECT uuid, tag, added, at FROM manual")?;
        let mut rows = stmt.query([])?;
        while let Some(r) = rows.next()? {
            marks.entry(r.get(0)?).or_default().push((r.get(1)?, r.get(2)?, r.get(3)?));
        }
    }
    for (keep, group) in sources {
        let mut last: HashMap<&str, (i64, f64)> = HashMap::new();
        for (tag, added, at) in group.iter().filter_map(|u| marks.get(u)).flatten() {
            if last.get(tag.as_str()).is_none_or(|x| *at > x.1) {
                last.insert(tag, (*added, *at));
            }
        }
        for (tag, (added, at)) in last {
            con.execute("INSERT OR REPLACE INTO manual VALUES (?,?,?,?)", params![keep, tag, added, at])?;
        }
    }
    Ok(con.commit()?)
}

// ---------- tags.db ----------
/// 開啟 tags.db，沒有就建立。
pub fn store(path: &Path) -> rusqlite::Result<Connection> {
    let con = Connection::open(path)?;
    con.busy_timeout(std::time::Duration::from_secs(10))?;
    con.execute_batch("CREATE TABLE IF NOT EXISTS manual (uuid TEXT, tag TEXT, added INTEGER, at REAL, PRIMARY KEY (uuid, tag));
        CREATE TABLE IF NOT EXISTS renames (old TEXT PRIMARY KEY, new TEXT);")?;
    Ok(con)
}

pub type Tagged = HashMap<String, BTreeSet<String>>;

/// 回傳 {照片 uuid: 標籤}，只含現在資料庫裡有的照片。
pub fn load(photos: &Connection, con: &Connection) -> rusqlite::Result<Tagged> {
    let renames: HashMap<String, Option<String>> = con.prepare("SELECT old, new FROM renames")?.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?.collect::<Result<_, _>>()?;
    let mut out = Tagged::new();
    // 舊版程式建的資料庫沒有 auto_tags 這張表
    if let Ok(mut stmt) = photos.prepare("SELECT uuid, tag FROM auto_tags") {
        let mut rows = stmt.query([])?;
        while let Some(r) = rows.next()? {
            let tag: String = r.get(1)?;
            if let Some(tag) = renames.get(&tag).cloned().unwrap_or(Some(tag)) {
                out.entry(r.get(0)?).or_default().insert(tag);
            }
        }
    }
    let known: HashSet<String> = photos.prepare("SELECT uuid FROM photos WHERE is_video = 0")?.query_map([], |r| r.get(0))?.collect::<Result<_, _>>()?;
    let mut stmt = con.prepare("SELECT uuid, tag, added FROM manual")?;
    let mut rows = stmt.query([])?;
    while let Some(r) = rows.next()? {
        let (uuid, tag): (String, String) = (r.get(0)?, r.get(1)?);
        if !known.contains(&uuid) {
            continue;
        }
        let tags = out.entry(uuid).or_default();
        if r.get(2)? { tags.insert(tag); } else { tags.remove(&tag); }
    }
    out.retain(|_, t| !t.is_empty());
    Ok(out)
}

fn now() -> f64 {
    std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_secs_f64()
}

/// pairs 是 [(照片 uuid, 標籤)]，added 是貼上還是移除。
pub fn mark(con: &Connection, pairs: &[(String, String)], added: bool) -> rusqlite::Result<()> {
    for (u, n) in pairs {
        con.execute("INSERT OR REPLACE INTO manual VALUES (?,?,?,?)", params![u, n, added, now()])?;
    }
    Ok(())
}

/// 整個標籤改名。new 已經存在的話就是合併，任一個標籤有的照片都算。
pub fn rename(photos: &Connection, con: &Connection, old: &str, new: &str) -> rusqlite::Result<()> {
    let current = load(photos, con)?;
    let mut touched: HashMap<String, bool> = HashMap::new();
    {
        let mut stmt = con.prepare("SELECT uuid, added FROM manual WHERE tag IN (?, ?)")?;
        let mut rows = stmt.query([old, new])?;
        while let Some(r) = rows.next()? {
            *touched.entry(r.get(0)?).or_default() |= r.get::<_, bool>(1)?;
        }
    }
    con.execute("DELETE FROM manual WHERE tag IN (?, ?)", [old, new])?;
    for (u, added) in touched {
        let has = current.get(&u).is_some_and(|t| t.contains(old) || t.contains(new));
        con.execute("INSERT INTO manual VALUES (?,?,?,?)", params![u, new, has || added, now()])?;
    }
    redirect(con, old, Some(new))
}

pub fn delete(con: &Connection, name: &str) -> rusqlite::Result<()> {
    con.execute("DELETE FROM manual WHERE tag = ?", [name])?;
    redirect(con, name, None)
}

/// 原本自動貼成 old 的，之後改貼 new。new 是空值代表不要再貼。
fn redirect(con: &Connection, old: &str, new: Option<&str>) -> rusqlite::Result<()> {
    con.execute("UPDATE renames SET new = ? WHERE new = ?", params![new, old])?;
    con.execute("INSERT OR IGNORE INTO renames VALUES (?, ?)", params![old, new])?;
    con.execute("DELETE FROM renames WHERE old = new", [])?;
    Ok(())
}

// ---------- 問句裡的 # ----------
static LIST_ALL: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^(?:請|幫我|給我|列出|顯示|找出|找|看|所有|全部|有哪些|哪些|的|有|照片|相片|\s|[，,。？?！!])*$").unwrap());

pub fn list_all(text: &str) -> bool {
    LIST_ALL.is_match(text).unwrap()
}

/// 把「#家人 去年拍了幾張 -#截圖」拆成 (要有的標籤, 要排除的標籤, 剩下的問句)。剩下空字串代表列出全部。
/// 「#家人去年拍了幾張」沒有空格時，用已經有的標籤去對，取最長的。places 是比對地名的規則，「#家人台南」才拆得開。
pub fn parse(question: &str, known: &HashSet<String>, places: &Regex) -> (Vec<String>, Vec<String>, String) {
    // 標籤後面沒有空格時，接著是這些字才拆開。「#家人們」不拆，會回答沒有這個標籤
    static ASK_START: LazyLock<Regex> = LazyLock::new(|| Regex::new(concat!(
        r"^(?:[\d的在到去拍有最哪每各]|[今去前昨]年|大前年|[今昨前]天|昨日|今日|大前天|上上?個?月|這個月|本月|上週|這週|本週|週[一二三四五六日末]|星期|平日|假日",
        r"|凌晨|早上|上午|中午|下午|傍晚|晚上|半夜|[一二三四五六七八九十]+[月年]|多少|幾|從|自從|近|過去|所有|全部|列出|照片|相片|影片|沒有)")).unwrap());
    // 句子裡有這些字就是在問問題，不是要列出照片。「最近幾個月」只是時間
    static ASKS: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"多少|哪(?!些$)|什麼|何時|(?<!最近)(?<!過去)幾[個次]").unwrap());
    // 「-」或「不要」寫在標籤前面，代表排除這個標籤
    static TAG: LazyLock<Regex> = LazyLock::new(|| {
        let not = r"(?:[-－]|不要)\s*(?=[#＃])";
        Regex::new(&format!(r"({not})?[#＃]((?:(?!{not})[^\s#＃、,，。？?！!])+)")).unwrap()
    });
    static SPACES: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\s+").unwrap());
    static PHOTO: LazyLock<Regex> = LazyLock::new(|| Regex::new("[張支部]|照片|相片|影片").unwrap());
    static AMOUNT: LazyLock<Regex> = LazyLock::new(|| Regex::new("(?:多少|幾|最[多少高])$").unwrap());
    static WHEN: LazyLock<Regex> = LazyLock::new(|| Regex::new("最[早晚新舊後].*什麼時候$").unwrap());

    let (mut names, mut without): (Vec<String>, Vec<String>) = (vec![], vec![]);
    let starts = |t: &str| ASK_START.is_match(t).unwrap() || places.find(t).unwrap().is_some_and(|m| m.start() == 0);
    let rest = TAG.replace_all(question, |m: &Captures| {
        let whole = &m[2];
        let word = if known.contains(whole) { whole } else {
            known.iter().filter(|k| whole.strip_prefix(k.as_str()).is_some_and(starts)).max_by_key(|k| k.len()).map_or(whole, |k| k)
        };
        let list = if m.get(1).is_some() { &mut without } else { &mut names };
        if !list.iter().any(|x| x == word) {
            list.push(word.to_string());
        }
        format!(" {}", &whole[word.len()..])
    }).replace(['#', '＃'], " ");
    let mut rest = SPACES.replace_all(&rest, " ").trim_matches([' ', '、', ',', '，']).to_string();
    if list_all(&rest) {
        rest.clear();
    } else if !PHOTO.is_match(&rest).unwrap() {
        rest = rest.trim_end_matches(['。', '？', '?', '！', '!', ' ']).to_string();
        if AMOUNT.is_match(&rest).unwrap() {
            rest += "照片";
        } else if WHEN.is_match(&rest).unwrap() {
            rest += "的照片";
        } else if !ASKS.is_match(&rest).unwrap() {
            rest = format!("列出{rest}的照片");
        }
    }
    (names, without, rest)
}
