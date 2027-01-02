//! 匯入：把資料夾裡的照片時間和 GPS 寫成 photos.db。對照片只讀不寫。photos_to_sqlite.py 的移植。
//! 做完才換上新的資料庫，舊的留成 photos.prev.db。
use crate::{events, photo, places, tags};
use rayon::prelude::*;
use rusqlite::{Connection, OpenFlags, params};
use sha1::{Digest, Sha1};
use sha2::Sha256;
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::error::Error;
use std::path::{MAIN_SEPARATOR, Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};

const ENOUGH: usize = 3; // 官方景點：拍幾張以上才算去過

/// 絕對路徑。Windows 會多出 \\?\ 開頭，要拿掉才和 Python 版的 uuid 相同。
fn resolve(p: &Path) -> std::io::Result<PathBuf> {
    let full = p.canonicalize()?;
    let s = full.to_string_lossy();
    Ok(match (s.strip_prefix(r"\\?\UNC\"), s.strip_prefix(r"\\?\")) {
        (Some(x), _) => format!(r"\\{x}").into(),
        (_, Some(x)) => x.into(),
        _ => full,
    })
}

fn walk(dir: &Path, out: &mut Vec<PathBuf>) -> std::io::Result<()> {
    for e in std::fs::read_dir(dir)? {
        let e = e?;
        let p = e.path();
        if e.file_type()?.is_dir() {
            walk(&p, out)?;
        } else if (photo::is_photo(&p) || photo::is_video(&p)) && !e.file_name().to_string_lossy().starts_with("._") {
            out.push(p); // ._ 是 Mac 在外接硬碟留的附屬檔
        }
    }
    Ok(())
}

/// Windows 排序不分大小寫。重複的照片留排最前面的一張，所以順序要和 Python 版相同。
fn order(p: &Path) -> Vec<String> {
    let s = p.to_string_lossy();
    let s = if cfg!(windows) { s.to_lowercase() } else { s.into_owned() };
    s.split(MAIN_SEPARATOR).map(String::from).collect()
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

fn uuid_of(p: &Path) -> String {
    hex(&Sha1::digest(p.to_string_lossy().replace(MAIN_SEPARATOR, "/")))
}

/// 回傳 [(留下的照片, 內容完全相同的其他照片)]。先比檔案大小，大小相同才讀內容。
fn same_content(photos: &[PathBuf]) -> Vec<(PathBuf, Vec<PathBuf>)> {
    let mut sizes: HashMap<u64, Vec<&PathBuf>> = HashMap::new();
    for p in photos {
        sizes.entry(p.metadata().map(|m| m.len()).unwrap_or(0)).or_default().push(p);
    }
    let same: Vec<Vec<&PathBuf>> = sizes.into_values().filter(|g| g.len() > 1).collect();
    let mut out: Vec<_> = same.par_iter().flat_map_iter(|group| {
        let mut found: Vec<(Vec<u8>, Vec<&PathBuf>)> = vec![];
        for p in group {
            let Ok(data) = std::fs::read(p) else { continue }; // 讀不到的不當成重複，後面會列入讀取失敗
            let h = Sha256::digest(&data).to_vec();
            match found.iter_mut().find(|(x, _)| *x == h) {
                Some((_, g)) => g.push(p),
                None => found.push((h, vec![p])),
            }
        }
        found.into_iter().filter(|(_, g)| g.len() > 1).map(|(_, g)| (g[0].clone(), g[1..].iter().map(|p| p.to_path_buf()).collect()))
    }).collect();
    out.sort();
    out
}

/// 上次匯入時略過的重複照片，{略過的 uuid: 留下的 uuid}。舊版程式建的資料庫沒有這張表。
fn old_copies(db: &Path) -> HashMap<String, String> {
    let read = || -> rusqlite::Result<HashMap<String, String>> {
        let con = Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
        con.prepare("SELECT uuid, kept FROM copies")?.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?.collect()
    };
    read().unwrap_or_default()
}

/// 事件名稱記在照片上。留下的那張沒有名稱時，用其他張的。
fn inherit_events(path: &Path, sources: &[(String, Vec<String>)]) -> Result<(), Box<dyn Error>> {
    let mut names = events::names(path)?;
    let found: Vec<_> = sources.iter().filter(|(keep, _)| !names.contains_key(keep))
        .filter_map(|(keep, group)| Some((keep.clone(), group.iter().find_map(|u| names.get(u))?.clone()))).collect();
    if !found.is_empty() {
        names.extend(found);
        events::save(path, &names)?;
    }
    Ok(())
}

/// 換上新資料庫。網頁剛好在讀的時候 Windows 不能換，所以多試幾次。
fn replace(new: &Path, db: &Path) -> Result<(), Box<dyn Error>> {
    if db.exists() {
        std::fs::copy(db, db.with_extension("prev.db"))?;
    }
    for left in (0..=50).rev() {
        match std::fs::rename(new, db) {
            Err(e) if e.kind() == std::io::ErrorKind::PermissionDenied && left > 0 => std::thread::sleep(std::time::Duration::from_millis(100)),
            Err(e) if e.kind() == std::io::ErrorKind::PermissionDenied => return Err("資料庫正被其他程式使用，換不上新資料，原本的資料沒有變".into()),
            r => return Ok(r?),
        }
    }
    unreachable!()
}

pub fn run(db: &Path, folders: &[PathBuf], exclude: &[String]) -> Result<(), Box<dyn Error>> {
    let rules = tags::Rules::new(&db.with_file_name("標籤設定.txt"))?;
    let mut excluded: BTreeMap<&String, usize> = exclude.iter().map(|n| (n, 0)).collect();
    let (mut found, mut roots) = (BTreeSet::new(), vec![]);
    for f in folders {
        let root = resolve(f).map_err(|_| format!("找不到資料夾：{}", f.display()))?;
        let mut here = vec![];
        walk(&root, &mut here)?;
        if here.is_empty() {
            return Err(format!("找不到照片：{}", f.display()).into());
        }
        for p in here {
            if found.contains(&p) {
                continue; // 資料夾互相包含時不會重複計算
            }
            let parent = p.strip_prefix(&root)?.parent().unwrap_or(Path::new(""));
            match parent.iter().map(|d| d.to_string_lossy().into_owned()).find(|d| excluded.contains_key(d)) {
                Some(d) => *excluded.get_mut(&d).unwrap() += 1,
                None => { found.insert(p); }
            }
        }
        roots.push(root);
    }
    for (name, n) in &excluded {
        if *n == 0 {
            return Err(format!("找不到要排除的資料夾：{name}").into());
        }
        println!("排除 {name}：{n} 個檔案");
    }
    let mut files: Vec<PathBuf> = found.into_iter().collect();
    files.sort_by_cached_key(|p| order(p));
    let (towns, landmarks, attractions) = (places::Towns::new()?, places::Landmarks::new(db)?, places::Attractions::new(db)?);

    // 主檔名相同，或多了 _live 的 .mov 是原況照片的附屬影片，不另外算一支
    let key = |p: &PathBuf, name: &str| (p.parent().map(Path::to_path_buf), name.to_string());
    let stills: HashSet<_> = files.iter().filter(|p| photo::is_photo(p)).map(|p| key(p, &photo::stem(p).to_lowercase())).collect();
    let total = files.len();
    files.retain(|p| {
        let name = photo::stem(p).to_lowercase();
        !(photo::is_video(p) && stills.contains(&key(p, name.strip_suffix("_live").unwrap_or(&name))))
    });
    let live = total - files.len();
    let photos: Vec<PathBuf> = files.iter().filter(|p| photo::is_photo(p)).cloned().collect();
    let copies: BTreeMap<PathBuf, Vec<PathBuf>> = same_content(&photos).into_iter().collect();
    let skipped: HashSet<&PathBuf> = copies.values().flatten().collect();
    files.retain(|p| !skipped.contains(p));

    let done = AtomicUsize::new(0);
    let info: Vec<Result<photo::Info, String>> = files.par_iter().map(|p| {
        let r = photo::read(p);
        let n = done.fetch_add(1, Ordering::Relaxed) + 1;
        if n.is_multiple_of(50) || n == files.len() {
            println!("進度 {n}/{}", files.len());
        }
        r
    }).collect();

    let gps = |r: &Result<photo::Info, String>| r.as_ref().ok().and_then(|x| x.gps);
    let nearest: Vec<Option<&str>> = info.iter().map(|r| attractions.find(gps(r)?)).collect();
    let mut count: HashMap<&str, usize> = HashMap::new();
    nearest.iter().flatten().for_each(|n| *count.entry(n).or_default() += 1);
    let mut coords: BTreeMap<String, (f64, f64)> =
        attractions.items.iter().filter(|(n, _, _)| count.get(n.as_str()).is_some_and(|c| *c >= ENOUGH)).map(|(n, a, o)| (n.clone(), (*a, *o))).collect();
    coords.extend(landmarks.0.iter().map(|(n, a, o, _)| (n.clone(), (*a, *o))));
    let hidden = places::misleading(&coords, &towns, &landmarks);

    let new = db.with_extension("new.db");
    if new.exists() {
        std::fs::remove_file(&new)?;
    }
    let mut con = Connection::open(&new)?;
    let tx = con.transaction()?;
    tx.execute_batch("CREATE TABLE photos (
            uuid TEXT PRIMARY KEY, filename TEXT, taken_at TEXT, country TEXT,
            region TEXT, city TEXT, place_name TEXT, latitude REAL,
            longitude REAL, is_video INTEGER);
        CREATE INDEX photos_filename ON photos (filename);
        CREATE TABLE files (uuid TEXT PRIMARY KEY, path TEXT);
        CREATE TABLE places (name TEXT PRIMARY KEY, latitude REAL, longitude REAL);
        CREATE TABLE visits (uuid TEXT, name TEXT);
        CREATE INDEX visits_name ON visits (name);
        CREATE TABLE auto_tags (uuid TEXT, tag TEXT, PRIMARY KEY (uuid, tag));
        CREATE TABLE copies (uuid TEXT PRIMARY KEY, kept TEXT, path TEXT);
        CREATE TABLE source (kind TEXT, value TEXT);")?;
    let (mut been, mut failed, mut tagged, none) = (HashSet::new(), vec![], 0, vec![]);
    for ((p, r), official) in files.iter().zip(&info).zip(&nearest) {
        let (uuid, is_video) = (uuid_of(p), photo::is_video(p));
        let same: Vec<&PathBuf> = std::iter::once(p).chain(copies.get(p).unwrap_or(&none)).collect();
        let taken = r.as_ref().ok().and_then(|x| x.taken).or_else(|| same.iter().find_map(|p| photo::time_from_name(p)));
        if let Err(e) = r {
            failed.push(e);
        }
        if !is_video {
            let shot = r.as_ref().is_ok_and(|x| tags::is_screenshot(&same, x.camera, &x.comment));
            let names = rules.tags(taken, &same, shot);
            tagged += !names.is_empty() as usize;
            for t in names {
                tx.prepare_cached("INSERT INTO auto_tags VALUES (?,?)")?.execute(params![uuid, t])?;
            }
        }
        tx.prepare_cached("INSERT INTO files VALUES (?,?)")?.execute(params![uuid, p.to_string_lossy()])?;
        let at = gps(r);
        let mut names = at.map(|g| landmarks.find(g)).unwrap_or_default();
        if let Some(n) = official.filter(|n| coords.contains_key(*n) && !names.iter().any(|x| x == n)) {
            names.push(n.to_string());
        }
        for n in &names {
            tx.prepare_cached("INSERT INTO visits VALUES (?,?)")?.execute(params![uuid, n])?;
            been.insert(n.clone());
        }
        let town = at.and_then(|g| towns.find(g));
        let shown = names.into_iter().filter(|n| !hidden.contains(n)).collect::<Vec<_>>().join("、");
        tx.prepare_cached("INSERT INTO photos VALUES (?,?,?,?,?,?,?,?,?,?)")?.execute(params![
            uuid, p.file_name().unwrap_or_default().to_string_lossy(), taken.map(|t| t.format("%Y-%m-%d %H:%M:%S").to_string()),
            town.map(|_| "台灣"), town.map(|t| t.0), town.map(|t| t.1), (!shown.is_empty()).then_some(shown), at.map(|g| g.0), at.map(|g| g.1), is_video])?;
    }
    for (n, (a, o)) in coords.iter().filter(|(n, _)| been.contains(*n)) {
        tx.execute("INSERT INTO places VALUES (?,?,?)", params![n, a, o])?;
    }
    for (kept, c) in copies.iter().flat_map(|(k, g)| g.iter().map(move |c| (k, c))) {
        tx.execute("INSERT INTO copies VALUES (?,?,?)", params![uuid_of(c), uuid_of(kept), c.to_string_lossy()])?;
    }
    // 記下這次選了什麼，網頁重新匯入時可以直接帶出來
    for (kind, value) in roots.iter().map(|r| ("folder", r.to_string_lossy().into_owned())).chain(exclude.iter().map(|n| ("exclude", n.clone()))) {
        tx.execute("INSERT INTO source VALUES (?,?)", params![kind, value])?;
    }
    let (n, t, g, c, v): (i64, i64, i64, i64, Option<i64>) = tx.query_row(
        "SELECT COUNT(*), COUNT(taken_at), COUNT(latitude), COUNT(city), SUM(is_video) FROM photos", [],
        |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?)))?;
    tx.commit()?;
    con.close().map_err(|e| e.1)?;

    // 留下的那張可能和上次不同，把貼過的標籤和改過的事件名稱帶過來
    let before = old_copies(db);
    let sources: Vec<(String, Vec<String>)> = files.iter().filter_map(|p| {
        let mut group: Vec<String> = std::iter::once(p).chain(copies.get(p).unwrap_or(&none)).map(|x| uuid_of(x)).collect();
        group.extend(group.iter().filter_map(|u| before.get(u).cloned()).collect::<Vec<_>>());
        (group.len() > 1).then(|| (group[0].clone(), group))
    }).collect();
    if !sources.is_empty() {
        tags::inherit(&db.with_file_name("tags.db"), &sources)?;
        inherit_events(&db.with_file_name("event_names.json"), &sources)?;
    }
    replace(&new, db)?;
    println!("總數 {n}（影片 {}），有時間 {t}，有 GPS {g}，有地名 {c}，略過原況影片 {live}，略過重複照片 {}，自動貼標籤 {tagged}，讀取失敗 {}", v.unwrap_or(0), skipped.len(), failed.len());
    failed.iter().take(10).for_each(|e| println!("   {e}"));
    Ok(())
}
