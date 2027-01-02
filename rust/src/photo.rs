//! 讀一張照片或一支影片的拍攝時間、座標、相機和註記。只讀不寫。
use chrono::NaiveDateTime;
use exif::{Exif, In, Tag, Value};
use fancy_regex::Regex;
use std::error::Error;
use std::io::{Read, Seek, SeekFrom};
use std::path::Path;
use std::sync::LazyLock;

#[derive(Default)]
pub struct Info {
    pub taken: Option<NaiveDateTime>,
    pub gps: Option<(f64, f64)>,
    pub camera: bool,
    pub comment: String,
}

pub fn suffix(p: &Path) -> String {
    p.extension().map(|e| e.to_string_lossy().to_lowercase()).unwrap_or_default()
}

pub fn stem(p: &Path) -> String {
    p.file_stem().unwrap_or_default().to_string_lossy().into_owned()
}

pub fn is_photo(p: &Path) -> bool {
    ["heic", "jpeg", "jpg", "png", "gif", "webp"].contains(&suffix(p).as_str())
}

pub fn is_video(p: &Path) -> bool {
    ["mov", "mp4"].contains(&suffix(p).as_str())
}

fn text(v: &Value) -> String {
    match v {
        Value::Ascii(x) => x.iter().map(|p| String::from_utf8_lossy(p)).collect::<Vec<_>>().join("\0"),
        Value::Undefined(x, _) | Value::Byte(x) => x.iter().map(|b| *b as char).collect(),
        _ => String::new(),
    }
}

fn field(e: &Exif, tag: Tag) -> String {
    e.get_field(tag, In::PRIMARY).map(|f| text(&f.value)).unwrap_or_default().trim_matches(['\0', ' ']).to_string()
}

fn degree(e: &Exif, tag: Tag, ref_tag: Tag) -> Option<f64> {
    let Value::Rational(v) = &e.get_field(tag, In::PRIMARY)?.value else { return None };
    let sign = text(&e.get_field(ref_tag, In::PRIMARY)?.value);
    let [d, m, s] = v[..] else { return None };
    let x = d.to_f64() + m.to_f64() / 60.0 + s.to_f64() / 3600.0;
    (!x.is_nan()).then_some(if sign == "S" || sign == "W" { -x } else { x })
}

/// 讀不到 EXIF 是 None。格式認不出來才是錯誤。
fn find_exif(data: &[u8]) -> Result<Option<Exif>, Box<dyn Error>> {
    let mut reader = exif::Reader::new();
    reader.continue_on_error(true);
    let found = if data.get(4..8) == Some(b"ftyp") {
        // 檔案裡可能有好幾份 EXIF，要取標明屬於主畫面的那一份
        let c = heic_rs::context::Context::open(data)?;
        let Some(raw) = c.exif(c.meta.primary)? else { return Ok(None) };
        reader.read_raw(raw.to_vec())
    } else if [&b"\xff\xd8\xff"[..], b"\x89PNG\r\n\x1a\n", b"GIF8", b"RIFF"].iter().any(|m| data.starts_with(m)) {
        reader.read_from_container(&mut std::io::Cursor::new(data))
    } else {
        return Err("不是看得懂的圖檔".into());
    };
    Ok(found.or_else(|e| e.distill_partial_result(|_| {})).ok())
}

static TAKEN: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^\d{4}:\d{1,2}:\d{1,2}\s+\d{1,2}:\d{1,2}:\d{1,2}$").unwrap());
static NAMED_TIME: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^[0-9]{8}_[0-9]{6}").unwrap());

fn read_photo(path: &Path) -> Result<Info, Box<dyn Error>> {
    let Some(e) = find_exif(&std::fs::read(path)?)? else { return Ok(Info::default()) };
    let raw = field(&e, Tag::DateTimeOriginal);
    let gps = degree(&e, Tag::GPSLatitude, Tag::GPSLatitudeRef).zip(degree(&e, Tag::GPSLongitude, Tag::GPSLongitudeRef));
    Ok(Info {
        taken: TAKEN.is_match(&raw)?.then(|| NaiveDateTime::parse_from_str(&raw, "%Y:%m:%d %H:%M:%S").ok()).flatten(),
        gps: gps.filter(|g| *g != (0.0, 0.0)), // 0,0 視為沒有 GPS
        camera: !(field(&e, Tag::Make) + &field(&e, Tag::Model)).is_empty(),
        comment: field(&e, Tag::UserComment),
    })
}

/// 從 mov/mp4 的 moov 區塊找 ISO 6709 座標，例如 +22.6273+120.3014/。
fn read_video_gps(path: &Path) -> Result<Option<(f64, f64)>, Box<dyn Error>> {
    let mut f = std::fs::File::open(path)?;
    let (size, mut pos) = (f.metadata()?.len(), 0);
    while pos + 8 <= size {
        let mut head = [0u8; 8];
        f.seek(SeekFrom::Start(pos))?;
        f.read_exact(&mut head)?;
        let mut length = u32::from_be_bytes(head[..4].try_into()?) as u64;
        if length == 1 {
            let mut long = [0u8; 8];
            f.read_exact(&mut long)?;
            length = u64::from_be_bytes(long);
        }
        if &head[4..] == b"moov" {
            f.seek(SeekFrom::Start(pos))?;
            let mut moov = vec![];
            f.take(if length == 0 { size - pos } else { length }).read_to_end(&mut moov)?;
            return Ok(iso6709(&moov));
        }
        if length < 8 {
            break;
        }
        pos = pos.saturating_add(length);
    }
    Ok(None)
}

fn iso6709(data: &[u8]) -> Option<(f64, f64)> {
    /// 從 at 開始讀「正負號、幾位整數、小數點、小數」，回傳 (數字, 下一個位置)。
    fn part(data: &[u8], at: usize, whole: usize) -> Option<(f64, usize)> {
        let dot = at + 1 + whole;
        if !matches!(data.get(at)?, b'+' | b'-') || *data.get(dot)? != b'.' || !data[at + 1..dot].iter().all(u8::is_ascii_digit) {
            return None;
        }
        let digits = data[dot + 1..].iter().take_while(|b| b.is_ascii_digit()).count();
        let end = dot + 1 + digits;
        (digits > 0).then(|| std::str::from_utf8(&data[at..end]).ok()?.parse().ok()).flatten().map(|x| (x, end))
    }
    (0..data.len()).find_map(|i| {
        let (lat, next) = part(data, i, 2)?;
        let (lon, end) = part(data, next, 3)?;
        matches!(data.get(end)?, b'+' | b'-' | b'/').then_some((lat, lon))
    })
}

pub fn read(path: &Path) -> Result<Info, String> {
    let r = if is_video(path) { read_video_gps(path).map(|gps| Info { gps, ..Info::default() }) } else { read_photo(path) };
    r.map_err(|e| format!("{}: {e}", path.file_name().unwrap_or_default().to_string_lossy()))
}

pub fn time_from_name(path: &Path) -> Option<NaiveDateTime> {
    let name = stem(path);
    NAMED_TIME.is_match(&name).ok()?.then(|| NaiveDateTime::parse_from_str(&name[..15], "%Y%m%d_%H%M%S").ok()).flatten()
}

/// 不是 HEIC 就回傳 None。
pub fn decode_heic(data: &[u8]) -> Option<Result<image::RgbImage, Box<dyn Error>>> {
    (data.get(4..8) == Some(b"ftyp")).then(|| {
        let mut options = heic_rs::DecodeOptions::default().with_layout(heic_rs::PixelLayout::Rgb8);
        options.max_pixels = Some(500_000_000); // 自己的全景照可能很大
        let im = heic_rs::decode(data, &options)?;
        Ok(image::RgbImage::from_raw(im.width as u32, im.height as u32, im.data).ok_or("畫面大小不對")?)
    })
}

/// EXIF 記的旋轉方向，1 到 8。沒有就是 1。
pub fn orientation(data: &[u8]) -> u8 {
    let value = find_exif(data).ok().flatten().and_then(|e| e.get_field(Tag::Orientation, In::PRIMARY)?.value.get_uint(0));
    value.and_then(|x| x.try_into().ok()).unwrap_or(1)
}
