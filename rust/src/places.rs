//! 座標換成鄉鎮和景點。全部在本機換算。
use std::collections::{BTreeMap, HashMap, HashSet};
use std::error::Error;
use std::io::Read;
use std::path::Path;

const REACH: f64 = 0.25; // 官方景點：幾公里內才算
const NEAR: f64 = 0.01; // 度，約 1 公里。海邊或港口的點可能落在界線外，取最近的鄉鎮

/// 資料庫旁邊有這個檔案就用它，沒有就用編進執行檔的。
pub fn beside(db: &Path, name: &str, builtin: &str) -> Result<String, Box<dyn Error>> {
    let p = db.with_file_name(name);
    let text = if p.exists() { std::fs::read_to_string(p)? } else { builtin.to_string() };
    Ok(text.trim_start_matches('\u{feff}').to_string())
}

struct Town {
    county: String,
    name: String,
    bounds: [f64; 4],
    rings: Vec<Vec<(f64, f64)>>,
}

pub struct Towns(Vec<Town>);

impl Towns {
    pub fn new() -> Result<Self, Box<dyn Error>> {
        let mut z = zip::ZipArchive::new(std::io::Cursor::new(include_bytes!("../../town_boundary/town.zip")))?;
        let mut load = |end: &str| -> Result<Vec<u8>, Box<dyn Error>> {
            let name = z.file_names().find(|n| n.starts_with("TOWN_MOI_") && n.ends_with(end)).ok_or("town.zip 少了檔案")?.to_string();
            let mut out = vec![];
            z.by_name(&name)?.read_to_end(&mut out)?;
            Ok(out)
        };
        let (shp, dbf) = (load(".shp")?, load(".dbf")?);
        let int = |b: &[u8], i: usize| u32::from_le_bytes(b[i..i + 4].try_into().unwrap()) as usize;
        let num = |i: usize| f64::from_le_bytes(shp[i..i + 8].try_into().unwrap());

        // dbf：檔頭 32 位元組，接著每欄 32 位元組的說明，再來是固定長度的紀錄
        let (head, size) = (u16::from_le_bytes([dbf[8], dbf[9]]) as usize, u16::from_le_bytes([dbf[10], dbf[11]]) as usize);
        let mut columns = HashMap::new();
        let mut at = 1;
        for c in dbf[32..head - 1].chunks_exact(32) {
            let name = String::from_utf8_lossy(&c[..11]).trim_end_matches('\0').to_string();
            columns.insert(name, (at, at + c[16] as usize));
            at += c[16] as usize;
        }
        let cell = |row: usize, name: &str| {
            let (a, b) = columns[name];
            String::from_utf8_lossy(&dbf[head + row * size + a..head + row * size + b]).trim().replace('臺', "台")
        };

        let (mut towns, mut pos) = (vec![], 100);
        while pos + 8 <= shp.len() {
            let length = u32::from_be_bytes(shp[pos + 4..pos + 8].try_into()?) as usize * 2;
            let r = pos + 8; // 形狀種類 4、範圍 32、環數 4、點數 4、每個環的起點、所有的點
            let (parts, points) = (int(&shp, r + 36), int(&shp, r + 40));
            let first = r + 44 + parts * 4;
            let starts: Vec<usize> = (0..parts).map(|i| int(&shp, r + 44 + i * 4)).chain([points]).collect();
            let rings = starts.windows(2).map(|w| (w[0]..w[1]).map(|i| (num(first + i * 16), num(first + i * 16 + 8))).collect()).collect();
            let row = towns.len();
            towns.push(Town { county: cell(row, "COUNTYNAME"), name: cell(row, "TOWNNAME"), bounds: [4, 12, 20, 28].map(|i| num(r + i)), rings });
            pos = r + length;
        }
        Ok(Towns(towns))
    }

    /// 回傳 (縣市, 鄉鎮)，不在台灣就是 None。
    pub fn find(&self, (lat, lon): (f64, f64)) -> Option<(&str, &str)> {
        let near = |t: &&Town| lon >= t.bounds[0] - NEAR && lat >= t.bounds[1] - NEAR && lon <= t.bounds[2] + NEAR && lat <= t.bounds[3] + NEAR;
        let close: Vec<&Town> = self.0.iter().filter(near).collect();
        let inside = close.iter().find(|t| t.contains(lon, lat));
        let hit = inside.or_else(|| {
            let (d, t) = close.iter().map(|t| (t.distance(lon, lat), t)).min_by(|a, b| a.0.total_cmp(&b.0))?;
            (d <= NEAR).then_some(t)
        })?;
        Some((&hit.county, &hit.name))
    }

    /// 所有縣市和鄉鎮的名稱，含去掉最後一個字的簡稱。
    fn words(&self) -> HashSet<String> {
        let full = self.0.iter().flat_map(|t| [&t.county, &t.name]);
        full.flat_map(|n| [n.clone(), n.chars().take(n.chars().count() - 1).collect()]).filter(|w: &String| w.chars().count() > 1).collect()
    }
}

impl Town {
    fn edges(&self) -> impl Iterator<Item = ((f64, f64), (f64, f64))> {
        self.rings.iter().flat_map(|r| r.windows(2).map(|w| (w[0], w[1])))
    }

    /// 往右畫一條線，穿過界線奇數次就在裡面。洞也是一個環，會自動扣掉。
    fn contains(&self, x: f64, y: f64) -> bool {
        self.edges().filter(|((ax, ay), (bx, by))| (ay > &y) != (by > &y) && x < (bx - ax) * (y - ay) / (by - ay) + ax).count() % 2 == 1
    }

    fn distance(&self, x: f64, y: f64) -> f64 {
        self.edges().map(|((ax, ay), (bx, by))| {
            let (dx, dy) = (bx - ax, by - ay);
            let t = if dx == 0.0 && dy == 0.0 { 0.0 } else { (((x - ax) * dx + (y - ay) * dy) / (dx * dx + dy * dy)).clamp(0.0, 1.0) };
            (x - ax - t * dx).hypot(y - ay - t * dy)
        }).fold(f64::MAX, f64::min)
    }
}

fn km(lat: f64, lon: f64, a: f64, o: f64) -> f64 {
    (lat - a).hypot((lon - o) * a.to_radians().cos()) * 111.2
}

/// 讀 CSV，回傳 (名稱, 數字欄位)。
fn table(text: &str, columns: &[&str]) -> Result<Vec<(String, Vec<f64>)>, Box<dyn Error>> {
    let mut file = csv::Reader::from_reader(text.as_bytes());
    let head = file.headers()?.clone();
    let find = |c: &str| head.iter().position(|h| h == c).ok_or(format!("沒有 {c} 欄位"));
    let (name, columns) = (find("name")?, columns.iter().map(|c| find(c)).collect::<Result<Vec<_>, _>>()?);
    file.records().map(|r| {
        let r = r?;
        Ok((r[name].to_string(), columns.iter().map(|i| r[*i].trim().parse()).collect::<Result<_, _>>()?))
    }).collect()
}

pub struct Landmarks(pub Vec<(String, f64, f64, f64)>);

impl Landmarks {
    pub fn new(db: &Path) -> Result<Self, Box<dyn Error>> {
        let text = beside(db, "landmarks.csv", include_str!("../../landmarks.csv"))?;
        Ok(Landmarks(table(&text, &["latitude", "longitude", "radius_km"])?.into_iter().map(|(n, v)| (n.replace('臺', "台"), v[0], v[1], v[2])).collect()))
    }

    /// 回傳範圍內的景點名稱，由小到大排列。
    pub fn find(&self, (lat, lon): (f64, f64)) -> Vec<String> {
        let mut hit: Vec<(f64, &String)> = self.0.iter().filter(|(_, a, o, r)| km(lat, lon, *a, *o) <= *r).map(|(n, _, _, r)| (*r, n)).collect();
        hit.sort_by(|a, b| a.0.total_cmp(&b.0).then(a.1.cmp(b.1)));
        hit.into_iter().map(|(_, n)| n.clone()).collect()
    }
}

/// 觀光署的景點只有一個點、沒有範圍，所以每張照片只配給最近的一個。
pub struct Attractions {
    pub items: Vec<(String, f64, f64)>,
    grid: HashMap<(i64, i64), Vec<usize>>,
}

fn cell(x: f64) -> i64 {
    (x * 100.0).round_ties_even() as i64
}

impl Attractions {
    pub fn new(db: &Path) -> Result<Self, Box<dyn Error>> {
        let text = beside(db, "attractions.csv", include_str!("../../attractions.csv"))?;
        let items: Vec<_> = table(&text, &["latitude", "longitude"])?.into_iter().map(|(n, v)| (n, v[0], v[1])).collect();
        let mut grid: HashMap<_, Vec<usize>> = HashMap::new();
        for (i, (_, a, o)) in items.iter().enumerate() {
            grid.entry((cell(*a), cell(*o))).or_default().push(i);
        }
        Ok(Attractions { items, grid })
    }

    pub fn find(&self, (lat, lon): (f64, f64)) -> Option<&str> {
        let mut best = (REACH, None);
        for (dy, dx) in (-1..=1).flat_map(|dy| (-1..=1).map(move |dx| (dy, dx))) {
            for i in self.grid.get(&(cell(lat) + dy, cell(lon) + dx)).into_iter().flatten() {
                let (name, a, o) = &self.items[*i];
                let d = km(lat, lon, *a, *o);
                if d < best.0 {
                    best = (d, Some(name.as_str()));
                }
            }
        }
        best.1
    }
}

/// 名稱裡有別的縣市、鄉鎮或景點的名字，例如信義區的「松山文創園區」。
/// 查詢用關鍵字比對地名，這種名稱會讓「在松山拍了幾張」算錯，所以只放在地圖上，不給模型查。
pub fn misleading(places: &BTreeMap<String, (f64, f64)>, towns: &Towns, landmarks: &Landmarks) -> HashSet<String> {
    let words = towns.words();
    let circles: HashSet<&String> = landmarks.0.iter().map(|x| &x.0).collect();
    places.iter().filter(|(name, at)| {
        if circles.contains(name) {
            return false;
        }
        let here = towns.find(**at).map(|(a, b)| format!("{a}{b}")).unwrap_or_default();
        let near = landmarks.find(**at);
        words.iter().any(|w| name.contains(w.as_str()) && !here.contains(w.as_str())) || circles.iter().any(|c| name.contains(c.as_str()) && !near.contains(c))
    }).map(|(name, _)| name.clone()).collect()
}
