//! 把照片依拍攝時間和座標分成事件，並保存使用者改過的事件名稱。events.py 的移植。
use chrono::{Datelike, NaiveDateTime};
use rusqlite::Connection;
use serde_json::{Map, Value, json};
use std::collections::{BTreeMap, HashSet};
use std::error::Error;
use std::path::Path;
use std::sync::Mutex;

const GAP_HOURS: i64 = 6; // 隔超過這麼久就算另一個事件
const TRIP_GAP_HOURS: i64 = 36; // 在外地時，隔夜不超過這麼久仍算同一趟
const AWAY_KM: f64 = 30.0; // 離家超過這個距離算外地
const MIN_PHOTOS: usize = 5; // 少於這個張數不列為事件

static LOCK: Mutex<()> = Mutex::new(());

struct Row {
    id: String,
    t: NaiveDateTime,
    pos: Option<(f64, f64)>,
    region: String,
    city: String,
    place: String,
}

pub struct Event {
    pub id: String,
    pub name: String,
    pub ids: Vec<String>,
    start: String,
    end: String,
}

pub struct Year {
    events: Vec<Event>,
    scattered: usize,
}

fn km(a: (f64, f64), b: (f64, f64)) -> f64 {
    let (p, q) = (a.0.to_radians(), b.0.to_radians());
    let h = ((q - p) / 2.0).sin().powi(2) + p.cos() * q.cos() * ((b.1 - a.1).to_radians() / 2.0).sin().powi(2);
    12742.0 * h.sqrt().asin()
}

/// 依出現順序計數，次數多的在前，同次數維持先後。
fn common<'a>(items: impl Iterator<Item = &'a str>) -> Vec<(&'a str, usize)> {
    let mut out: Vec<(&str, usize)> = vec![];
    for x in items {
        match out.iter_mut().find(|(k, _)| *k == x) {
            Some((_, n)) => *n += 1,
            None => out.push((x, 1)),
        }
    }
    out.sort_by_key(|(_, n)| std::cmp::Reverse(*n));
    out
}

/// 拍照天數最多的 0.1 度格當成家。
fn home(rows: &[Row]) -> Option<(f64, f64)> {
    let mut days: Vec<(String, HashSet<_>)> = vec![];
    for r in rows {
        let Some((a, o)) = r.pos else { continue };
        let cell = format!("{a:.1} {o:.1}");
        let i = days.iter().position(|(c, _)| *c == cell).unwrap_or_else(|| { days.push((cell, HashSet::new())); days.len() - 1 });
        days[i].1.insert(r.t.date());
    }
    let most = days.iter().map(|(_, d)| d.len()).max()?;
    let (a, o) = days.iter().find(|(_, d)| d.len() == most)?.0.split_once(' ')?;
    Some((a.parse().ok()?, o.parse().ok()?))
}

fn median(mut x: Vec<f64>) -> f64 {
    x.sort_by(f64::total_cmp);
    let n = x.len();
    if n % 2 == 1 { x[n / 2] } else { (x[n / 2 - 1] + x[n / 2]) / 2.0 }
}

fn away(rows: &[Row], home: Option<(f64, f64)>) -> Option<bool> {
    let pts: Vec<_> = rows.iter().filter_map(|r| r.pos).collect();
    if pts.is_empty() {
        return None;
    }
    Some(km((median(pts.iter().map(|p| p.0).collect()), median(pts.iter().map(|p| p.1).collect())), home?) > AWAY_KM)
}

/// rows 是同一年、依時間排好的照片。回傳 (事件清單，零星照片數)。
fn group(rows: Vec<Row>) -> (Vec<Vec<Row>>, usize) {
    let (home, total) = (home(&rows), rows.len());
    let mut sessions: Vec<Vec<Row>> = vec![];
    for r in rows {
        match sessions.last_mut() {
            Some(s) if (r.t - s[s.len() - 1].t).num_seconds() <= GAP_HOURS * 3600 => s.push(r),
            _ => sessions.push(vec![r]),
        }
    }
    let far: Vec<Option<bool>> = sessions.iter().map(|s| away(s, home)).collect();
    let gap: Vec<i64> = sessions.windows(2).map(|w| (w[1][0].t - w[0][w[0].len() - 1].t).num_seconds()).collect();
    let (mut groups, mut i, mut rest) = (vec![], 0, sessions.into_iter());
    while i < far.len() {
        let mut last = i;
        if far[i] == Some(true) {
            let mut k = i + 1;
            // 沒有座標的段落，前後都在外地才併入
            while k < far.len() && far[k] != Some(false) && gap[k - 1] <= TRIP_GAP_HOURS * 3600 {
                if far[k] == Some(true) {
                    last = k;
                }
                k += 1;
            }
        }
        groups.push(rest.by_ref().take(last + 1 - i).flatten().collect::<Vec<Row>>());
        i = last + 1;
    }
    groups.retain(|g| g.len() >= MIN_PHOTOS);
    let used: usize = groups.iter().map(Vec::len).sum();
    (groups, total - used)
}

fn auto_name(rows: &[Row]) -> String {
    let day = format!("{}/{}", rows[0].t.month(), rows[0].t.day());
    let geo: Vec<&Row> = rows.iter().filter(|r| !r.region.is_empty()).collect();
    if geo.is_empty() {
        return day + "（沒有地點）";
    }
    let share = |n: usize, part: f64| n as f64 >= part * geo.len() as f64;
    if let Some((p, n)) = common(geo.iter().flat_map(|r| r.place.split('、')).filter(|p| !p.is_empty())).first()
        && share(*n, 0.3) {
        return p.to_string();
    }
    if let Some((c, n)) = common(geo.iter().map(|r| r.city.as_str()).filter(|c| !c.is_empty())).first()
        && share(*n, 0.5) {
        return format!("{day} {c}");
    }
    let regions = common(geo.iter().map(|r| r.region.as_str()));
    format!("{day} {}", regions.iter().take(2).map(|(r, _)| *r).collect::<Vec<_>>().join("、"))
}

pub fn names(path: &Path) -> Result<Map<String, Value>, Box<dyn Error>> {
    if path.exists() { Ok(serde_json::from_str(&std::fs::read_to_string(path)?)?) } else { Ok(Map::new()) }
}

pub fn save(path: &Path, names: &Map<String, Value>) -> Result<(), Box<dyn Error>> {
    let tmp = path.with_extension("json.tmp");
    std::fs::write(&tmp, serde_json::to_string_pretty(names)?)?;
    Ok(std::fs::rename(tmp, path)?)
}

pub fn load(con: &Connection, names_path: &Path) -> Result<BTreeMap<i32, Year>, Box<dyn Error>> {
    let (names, mut years) = (names(names_path)?, BTreeMap::<i32, Vec<Row>>::new());
    let mut stmt = con.prepare("SELECT uuid, taken_at, latitude, longitude, region, city, place_name FROM photos
        WHERE is_video = 0 AND taken_at IS NOT NULL ORDER BY taken_at, uuid")?;
    let mut rows = stmt.query([])?;
    while let Some(r) = rows.next()? {
        let text = |i| r.get::<_, Option<String>>(i).map(Option::unwrap_or_default);
        let (lat, lon): (Option<f64>, Option<f64>) = (r.get(2)?, r.get(3)?);
        let t = NaiveDateTime::parse_from_str(&text(1)?, "%Y-%m-%d %H:%M:%S")?;
        years.entry(t.year()).or_default().push(Row { id: r.get(0)?, t, pos: lat.zip(lon), region: text(4)?, city: text(5)?, place: text(6)? });
    }
    Ok(years.into_iter().map(|(year, rows)| {
        let (groups, scattered) = group(rows);
        let events = groups.iter().rev().map(|g| {
            // 名稱記在照片上，重新匯入或多了幾張照片後仍對得回來
            let named = common(g.iter().filter_map(|r| names.get(&r.id)?.as_str()));
            Event {
                id: g[0].id.clone(),
                name: named.first().map_or_else(|| auto_name(g), |(n, _)| n.to_string()),
                ids: g.iter().map(|r| r.id.clone()).collect(),
                start: g[0].t.date().to_string(),
                end: g[g.len() - 1].t.date().to_string(),
            }
        }).collect();
        (year, Year { events, scattered })
    }).collect())
}

/// 有 q 就跨年份比對事件名稱，否則列出某一年。
pub fn listing(years: &BTreeMap<i32, Year>, year: Option<i32>, q: Option<&str>) -> Value {
    let squash = |t: &str| t.split_whitespace().collect::<String>().to_lowercase();
    let public = |e: &Event| json!({"id": e.id, "name": e.name, "start": e.start, "end": e.end, "count": e.ids.len(), "cover": e.ids[e.ids.len() / 2]});
    if let Some(q) = q.map(squash) {
        let hit = years.values().rev().flat_map(|y| &y.events).filter(|e| !q.is_empty() && squash(&e.name).contains(&q));
        return json!({"events": hit.map(public).collect::<Vec<_>>()});
    }
    let Some(year) = year.filter(|y| years.contains_key(y)).or(years.keys().last().copied()) else { return json!({"years": [], "events": []}) };
    let y = &years[&year];
    json!({"years": years.keys().rev().collect::<Vec<_>>(), "year": year, "events": y.events.iter().map(public).collect::<Vec<_>>(), "scattered": y.scattered})
}

pub fn find(years: BTreeMap<i32, Year>, id: &str) -> Option<Event> {
    years.into_values().flat_map(|y| y.events).find(|e| e.id == id)
}

pub fn rename(path: &Path, ids: &[String], name: &str) -> Result<(), Box<dyn Error>> {
    let _guard = LOCK.lock();
    let mut names = names(path)?;
    names.extend(ids.iter().map(|i| (i.clone(), json!(name))));
    save(path, &names)
}
