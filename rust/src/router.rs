//! router.py 的原樣移植，順序和判斷都照原檔，連原檔的怪行為也保留，兩版才能逐題比對。
//! classifier.json 和地名清單編進執行檔，不用另外帶檔案。
use crate::places::beside;
use fancy_regex::{Captures, Regex};
use rusqlite::Connection;
use std::collections::{BTreeSet, HashMap, HashSet};
use std::error::Error;
use std::path::Path;

const KINDS: [&str; 6] = ["計數", "列表", "最早最新", "分組統計", "哪個最多", "轉交"];
const YEAR: &str = "strftime('%Y', taken_at)";
const MONTH: &str = "strftime('%Y-%m', taken_at)";
const DAY: &str = "date(taken_at)";
// 代表已抽出的詞。用私人使用區的字元，不會和問句裡的字相同
const P: &str = "\u{e000}";
const T: &str = "\u{e001}";
const SEP: &str = "\u{e002}";

// ---------- 地名 ----------
const COUNTY: &str = "台北市 新北市 桃園市 台中市 台南市 高雄市 基隆市 新竹市 新竹縣 苗栗縣 彰化縣 南投縣 雲林縣 嘉義市 嘉義縣 屏東縣 宜蘭縣 花蓮縣 台東縣 澎湖縣 金門縣 連江縣";
const NOT_PLACE: &str = "大樹 花壇 水上 大湖 獅子 牡丹 三星 布袋 楊梅 觀音 將軍 高樹 大肚 太平 成功 冬山 竹田 鹽水 海端 春日 安定 寶山 天坑 石兔 城隍廟 孔子廟 文昌宮";
const TAIL: &str = "(國家森林遊樂區|森林遊樂區|國家風景區|風景區|藝術特區|文化創意園區|文創園區|文化園區|觀光工廠|休閒農場|生態農場|登山步道|自然步道|親水公園|紀念館|遊憩區|園區)$";

fn chars(s: &str) -> usize {
    s.chars().count()
}

fn without_last(s: &str) -> String {
    let mut c = s.chars();
    c.next_back();
    c.as_str().to_string()
}

/// 回傳 {地名: 是不是國家}。國外地名只收資料庫裡有的，沒有的就轉交，不回答 0。
fn load_places(con: &Connection, db: &Path) -> Result<HashMap<String, bool>, Box<dyn Error>> {
    let mut names: HashSet<String> = COUNTY.split_whitespace().chain(include_str!("../../towns.txt").split_whitespace()).map(String::from).collect();
    let tail = Regex::new(TAIL)?;
    for text in [beside(db, "attractions.csv", include_str!("../../attractions.csv"))?, beside(db, "landmarks.csv", include_str!("../../landmarks.csv"))?] {
        let mut file = csv::Reader::from_reader(text.as_bytes());
        let col = file.headers()?.iter().position(|h| h == "name").ok_or("沒有 name 欄位")?;
        for r in file.records() {
            let name = r?[col].trim().replace('臺', "台");
            let short = tail.replace_all(&name, "").into_owned();
            if chars(&short) > 2 {
                names.insert(short);
            }
            names.insert(name);
        }
    }
    let mut countries = HashSet::from(["台灣".to_string()]);
    let mut stmt = con.prepare("SELECT DISTINCT country, region, city, place_name FROM photos")?;
    let mut rows = stmt.query([])?;
    while let Some(r) = rows.next()? {
        countries.extend(r.get::<_, Option<String>>(0)?.filter(|x| !x.is_empty()));
        names.extend(r.get::<_, Option<String>>(1)?);
        names.extend(r.get::<_, Option<String>>(2)?);
        names.extend(r.get::<_, Option<String>>(3)?.unwrap_or_default().split('、').map(String::from));
    }
    let short: Vec<String> = names.iter().filter(|n| chars(n) > 2 && n.ends_with(['縣', '市', '鄉', '鎮', '區'])).map(|n| without_last(n)).collect();
    names.extend(short);
    let not_place: HashSet<&str> = NOT_PLACE.split_whitespace().collect();
    let mut places: HashMap<String, bool> =
        names.into_iter().filter(|n| chars(n) > 1 && !not_place.contains(n.as_str()) && !n.contains(['\'', '%', '_'])).map(|n| (n, false)).collect();
    places.extend(countries.into_iter().map(|c| (c, true)));
    Ok(places)
}

fn place_sql(name: &str, is_country: bool) -> String {
    if is_country {
        return format!("country LIKE '%{name}%'");
    }
    format!("(region LIKE '%{name}%' OR city LIKE '%{name}%' OR place_name LIKE '%{name}%')")
}

// ---------- 時間 ----------
const CN: &str = "一二三四五六七八九";
const NUM: &str = r"\d+|[一二兩三四五六七八九十]+";
const M: &str = "(1[0-2]|0?[1-9]|十[一二]?|[一二三四五六七八九])月份?";

fn cn(s: &str) -> Option<usize> {
    let mut c = s.chars();
    let (x, None) = (c.next()?, c.next()) else { return None };
    CN.chars().position(|y| y == x).map(|i| i + 1)
}

/// 回傳十進位數字的文字（不補零），位數不限。
fn number(s: &str) -> Option<String> {
    if s.starts_with(char::is_numeric) && !s.starts_with(|c| CN.contains(c) || c == '兩' || c == '十') {
        let digits: Option<String> = s.chars().map(|c| {
            let c = if ('０'..='９').contains(&c) { char::from_u32(c as u32 - '０' as u32 + '0' as u32)? } else { c };
            c.is_ascii_digit().then_some(c)
        }).collect();
        let digits = digits?;
        let short = digits.trim_start_matches('0');
        return Some(if short.is_empty() { "0" } else { short }.to_string());
    }
    let s = s.replace('兩', "二");
    let Some((a, b)) = s.split_once('十') else { return cn(&s).map(|n| n.to_string()) };
    let a = if a.is_empty() { 1 } else { cn(a)? };
    let b = if b.is_empty() { 0 } else { cn(b)? };
    Some((a * 10 + b).to_string())
}

fn year_ago(n: u32) -> String {
    if n == 0 { "strftime('%Y', 'now', 'localtime')".into() } else { format!("strftime('%Y', 'now', 'localtime', 'start of year', '-{n} year')") }
}

fn ago(word: &str) -> String {
    year_ago(match word { "去年" => 1, "前年" => 2, "大前年" => 3, _ => 0 })
}

fn two(s: &str) -> String {
    format!("{:0>2}", number(s).unwrap_or_default())
}

type Make = Box<dyn Fn(&Captures) -> Option<String> + Send + Sync>;

fn fixed(s: String) -> Make {
    Box::new(move |_| Some(s.clone()))
}

fn time_rules() -> Vec<(String, Make)> {
    const Y4: &str = r"(?<!\d)((?:19|20)\d\d)";
    vec![
        (format!("{Y4}年(1[0-2]|0?[1-9])月(3[01]|[12]\\d|0?[1-9])[日號]"), Box::new(|m| Some(format!("{DAY} = '{}-{}-{}'", &m[1], two(&m[2]), two(&m[3]))))),
        (format!(r"{Y4}([/-])(1[0-2]|0?[1-9])\2(3[01]|[12]\d|0?[1-9])(?!\d)"), Box::new(|m| Some(format!("{DAY} = '{}-{}-{}'", &m[1], two(&m[3]), two(&m[4]))))),
        (format!("{Y4}年{M}"), Box::new(|m| Some(format!("{MONTH} = '{}-{}'", &m[1], two(&m[2]))))),
        (format!(r"{Y4}[/-](1[0-2]|0?[1-9])(?![\d/-])"), Box::new(|m| Some(format!("{MONTH} = '{}-{}'", &m[1], two(&m[2]))))),
        (format!(r"{Y4}(?:年(?:一整年|整年)?|那年|那一年|(?![\d年]))"), Box::new(|m| Some(format!("{YEAR} = '{}'", &m[1])))),
        (format!("(大前年|今年|去年|前年)的?{M}"), Box::new(|m| Some(format!("{MONTH} = {} || '-{}'", ago(&m[1]), two(&m[2]))))),
        ("(?:自從|從)?(大前年|去年|前年)(?:開始|起)?(?:一直)?(?:以來|到現在|到目前為止|到目前|至今(?!年))".into(), Box::new(|m| Some(format!("{YEAR} >= {}", ago(&m[1]))))),
        ("(大前年|今年|去年|前年)(?:一整年|整年|以來|到現在|到目前為止|到目前|至今)?".into(), Box::new(|m| Some(format!("{YEAR} = {}", ago(&m[1]))))),
        ("上上個?月".into(), fixed(format!("{MONTH} = strftime('%Y-%m', 'now', 'localtime', 'start of month', '-2 month')"))),
        ("上個?月".into(), fixed(format!("{MONTH} = strftime('%Y-%m', 'now', 'localtime', 'start of month', '-1 month')"))),
        ("(?:這個月|本月)(?:到現在|到目前為止|以來)?".into(), fixed(format!("{MONTH} = strftime('%Y-%m', 'now', 'localtime')"))),
        ("大前天".into(), fixed(format!("{DAY} = date('now', 'localtime', '-3 day')"))),
        ("前天".into(), fixed(format!("{DAY} = date('now', 'localtime', '-2 day')"))),
        ("昨天|昨日".into(), fixed(format!("{DAY} = date('now', 'localtime', '-1 day')"))),
        ("今天|今日".into(), fixed(format!("{DAY} = date('now', 'localtime')"))),
        // 原檔遇到 0 天時會得到空條件，等於沒有限制時間，這裡照做
        (format!("(?:最近|近|過去)({NUM})天"), Box::new(|m| number(&m[1]).map(|n| if n == "0" { String::new() } else { format!("{DAY} > date('now', 'localtime', '-{n} day')") }))),
    ]
}

// ---------- 其他條件 ----------
const GPS: &str = "(?:GPS|gps|定位資訊|定位|座標|位置資料|位置資訊|地點資訊|地點資料|地點|位置)";
const UNIT_WORD: [(&str, &str); 5] = [("年", "年度|年份|年"), ("月", "月份|月"), ("縣市", "縣市|城市"), ("鄉鎮", "鄉鎮市區|鄉鎮區|鄉鎮|區"), ("國家", "國家|國")];
const SORT_DESC: &str = "(?:請?(?:按|照|依)?(?:時間|日期)?(?:從|由)新到舊|(?:時間|日期)?(?:從|由)近到遠|(?:最新|新)的(?:排|放)?(?:在)?(?:最)?前面?|從最新的?開始|日期新的先)";
const SORT_ASC: &str = "(?:請?(?:按|照|依)?(?:拍攝)?(?:時間|日期)?(?:(?:從|由)舊到新|(?:從|由)早到晚)|(?:最舊|舊|最早)的(?:排|放)?(?:在)?(?:最)?前面?|從最早的?開始|日期舊的先|(?:按|照|依)(?:時間|日期)(?:先後|順序))";
const UNTIL_NOW: &str = "到目前為止|到現在為止|到現在|目前|至今|現在";
const ABOUT_ME: &str = "(?:有|拍到?|錄到?)我(?!拍|錄|在|去|到|的[照影])|有我的[照影]"; // 問的是畫面裡的人

// 不影響答案的字。沒列在這裡、也沒被前面抽走的字，就算沒對應到
const FILLER: &str = "麻煩查一下 想問一下 查一下 算一下 我想知道 我想看 我要看 給我看 列給我 幫我 給我 請問 麻煩 請 欸 \
    都找出來 找出來 列出來 找出 列出 列一下 顯示 統計 清單 有哪些 是哪些 哪些 排列 排好 排序 排 \
    手機裡面 手機裡 電腦裡 硬碟裡 相簿裡 資料庫裡面 資料庫裡 圖庫裡 資料夾裡 這裡面 這裡 \
    全部加起來 加起來 全部 所有 總共 一共 總數 總量 數量 張數 張總數 分別 到底 究竟 那邊 這邊 裡面 \
    是多少 有多少 多少 是幾 幾 數 拍攝 拍照 拍 錄 過 了 的 在 去 到 於 我 有 是 把 找 查 算 看 列 共 各 裡 \
    張 支 部 個 嗎 呢 啊 呀 吧";

fn dims(key: &str) -> (&'static str, &'static str) {
    match key {
        "年" => (YEAR, "y"),
        "月" => (MONTH, "ym"),
        "天" => (DAY, "d"),
        "縣市" => ("region", ""),
        "鄉鎮" => ("city", ""),
        _ => ("country", ""),
    }
}

fn longest_first<'a>(words: impl Iterator<Item = &'a str>) -> String {
    let mut words: Vec<&str> = words.collect();
    words.sort_by_key(|w| std::cmp::Reverse(chars(w)));
    words.iter().map(|w| fancy_regex::escape(w).into_owned()).collect::<Vec<_>>().join("|")
}

fn grams(text: &str) -> BTreeSet<String> {
    let c: Vec<char> = format!("^{text}$").chars().collect();
    (1..=3).flat_map(|n| c.windows(n)).map(|w| w.iter().collect()).collect()
}

pub struct Answer {
    pub sql: Option<String>,
    pub kind: &'static str,
    pub confidence: f64,
    pub why: Option<String>,
}

pub struct Router {
    places: HashMap<String, bool>,
    pub place_re: Regex,
    punctuation: Regex,
    times: Vec<(Regex, Make)>,
    rules: Rules,
    weights: HashMap<String, Vec<f64>>,
    bias: Vec<f64>,
    threshold: f64,
}

impl Router {
    pub fn new(con: &Connection, db: &Path) -> Result<Self, Box<dyn Error>> {
        let places = load_places(con, db)?;
        let m: serde_json::Value = serde_json::from_str(include_str!("../../classifier.json"))?;
        let times = time_rules().into_iter().map(|(p, make)| Ok((Regex::new(&p)?, make))).collect::<Result<_, fancy_regex::Error>>()?;
        Ok(Router {
            place_re: Regex::new(&longest_first(places.keys().map(String::as_str)))?,
            punctuation: Regex::new(r"[\s\x1c-\x1f，。？?、！!,：:（）()「」]")?,
            times,
            rules: Rules::new()?,
            weights: serde_json::from_value(m["weights"].clone())?,
            bias: serde_json::from_value(m["bias"].clone())?,
            threshold: m["threshold"].as_f64().ok_or("沒有 threshold")?,
            places,
        })
    }

    /// 抽出地點和時間，回傳 (換成代號的問句, 地點條件, 時間條件)。
    fn mask(&self, question: &str) -> (String, Vec<String>, Vec<Option<String>>) {
        let (mut places, mut times) = (vec![], vec![]);
        let text = question.replace('臺', "台");
        let text = self.punctuation.replace_all(&text, "");
        // 頓號在上一行拿掉了，連在一起的兩個地名會轉交
        let mut text = self.place_re.replace_all(&text, |m: &Captures| {
            places.push(place_sql(&m[0], self.places[&m[0]]));
            P
        }).into_owned();
        for (pattern, make) in &self.times {
            text = pattern.replace_all(&text, |m: &Captures| {
                times.push(make(m));
                T
            }).into_owned();
        }
        (text, places, times)
    }

    /// 回傳 (句型, 信心 0 到 1)。
    fn classify(&self, masked: &str) -> (&'static str, f64) {
        let mut scores = self.bias.clone();
        for w in grams(masked).iter().filter_map(|g| self.weights.get(g)) {
            for (s, x) in scores.iter_mut().zip(w) {
                *s += x;
            }
        }
        let top = scores.iter().cloned().fold(f64::MIN, f64::max);
        let best = scores.iter().position(|s| *s == top).unwrap();
        let sum: f64 = scores.iter().map(|s| (s - top).exp()).sum();
        (KINDS[best], 1.0 / sum)
    }

    pub fn explain(&self, question: &str) -> Answer {
        let (masked, places, times) = self.mask(question);
        let (kind, confidence) = self.classify(&masked);
        let result = if kind == "轉交" {
            Err("分類器判斷要轉交".to_string())
        } else if confidence < self.threshold {
            Err(format!("信心 {confidence:.2} 低於 {}", self.threshold))
        } else {
            self.rules.fill(kind, masked, places, times)
        };
        let confidence = format!("{confidence:.3}").parse().unwrap();
        match result {
            Ok(sql) => Answer { sql: Some(sql), kind, confidence, why: None },
            Err(why) => Answer { sql: None, kind, confidence, why: Some(why) },
        }
    }
}

/// 組 SQL 用的規則，只編譯一次。
struct Rules {
    about_me: Regex,
    two_places: Regex,
    until_now: Regex,
    gps_no: Regex,
    gps_yes: Regex,
    photo: Regex,
    video: Regex,
    video_unit: Regex,
    each: Vec<(&'static str, Regex)>,
    top: Regex,
    most: Regex,
    limit: Regex,
    which: Vec<(&'static str, Regex)>,
    which_n: Vec<(&'static str, Regex)>,
    sort_desc: Regex,
    sort_asc: Regex,
    first: Regex,
    last: Regex,
    first_one: Regex,
    single: Regex,
    amount: Regex,
    filler: Regex,
}

/// 把找到的詞換成 SEP，回傳每個詞的第一個有對到的群組。
fn take(text: &mut String, pattern: &Regex) -> Vec<String> {
    let mut hits = vec![];
    *text = pattern.replace_all(text, |m: &Captures| {
        hits.push(m.iter().skip(1).flatten().next().map_or(String::new(), |g| g.as_str().to_string()));
        SEP
    }).into_owned();
    hits
}

impl Rules {
    fn new() -> Result<Self, fancy_regex::Error> {
        let build = |list: Vec<(&'static str, String)>| list.into_iter().map(|(d, p)| Ok((d, Regex::new(&p)?))).collect::<Result<Vec<_>, fancy_regex::Error>>();
        let mut which: Vec<_> = UNIT_WORD.iter().map(|(d, w)| (*d, format!("哪一?個?(?:{w})"))).collect();
        which.push(("天", "哪一?個?(?:天|日)".into()));
        let mut which_n: Vec<_> = UNIT_WORD.iter().map(|(d, w)| (*d, format!("(?:{w})"))).collect();
        which_n.push(("天", "(?:日子|天)".into()));
        let units = UNIT_WORD.iter().map(|(_, w)| *w).chain(["日子|天"]).collect::<Vec<_>>();
        Ok(Rules {
            about_me: Regex::new(ABOUT_ME)?,
            two_places: Regex::new(&format!("{P}(?:和|跟|或|與){P}"))?,
            until_now: Regex::new(UNTIL_NOW)?,
            gps_no: Regex::new(&format!("(?:沒有|沒|無|缺少)(?:記錄到?|標記?)?{GPS}"))?,
            gps_yes: Regex::new(&format!("(?:帶有|有)(?:記錄到?|標記?)?{GPS}(?:的紀錄|的記錄)?"))?,
            photo: Regex::new("照片|相片")?,
            video: Regex::new("影片")?,
            video_unit: Regex::new("[支部]")?,
            each: build(UNIT_WORD.iter().map(|(d, w)| (*d, format!("(?:每一個|每個|每一|每|各個|各|不同)(?:{w})|(?:依照|依|按照|按)(?:{w})(?:分開列|分開|分組|統計|分)"))).collect())?,
            top: Regex::new(&format!("最多|數量最高|前(?:{NUM})名"))?,
            most: Regex::new("數量最多|數量最高|最多")?,
            limit: Regex::new(&format!("前({NUM})名的?|前?({NUM})個(?={})", units.join("|")))?,
            which: build(which)?,
            which_n: build(which_n)?,
            sort_desc: Regex::new(SORT_DESC)?,
            sort_asc: Regex::new(SORT_ASC)?,
            first: Regex::new("最早|最舊")?,
            last: Regex::new("最新|最近|最後")?,
            first_one: Regex::new("第一[張支部次個]")?,
            single: Regex::new("(?:是)?(?:哪一?|那一?|一)[張支部次個]|什麼時候")?,
            amount: Regex::new(&format!("({NUM})[張支部]"))?,
            filler: Regex::new(&longest_first(FILLER.split_whitespace()))?,
        })
    }

    /// 依句型組出 SQL，答不了時回傳轉交的原因。
    fn fill(&self, kind: &str, mut text: String, mut places: Vec<String>, times: Vec<Option<String>>) -> Result<String, String> {
        let has = |re: &Regex, text: &str| re.is_match(text).unwrap();
        let fail = |why: &str| Err(why.to_string());
        const MISMATCH: &str = "條件和句型對不上";

        if has(&self.about_me, &text) {
            return fail("問的可能是畫面裡的人");
        }
        if times.contains(&None) || times.len() > 1 {
            return fail("時間不只一個或看不懂");
        }
        if places.len() == 2 && has(&self.two_places, &text) {
            text = self.two_places.replace_all(&text, P).into_owned();
            places = vec![format!("({} OR {})", places[0], places[1])];
        }
        if places.len() > 1 {
            return fail("地點不只一個");
        }
        if text.contains(&format!("到{T}")) {
            return fail("時間是範圍");
        }
        let mut found = |re: &Regex| !take(&mut text, re).is_empty();
        if found(&self.until_now) && !times.is_empty() {
            return fail("時間是範圍");
        }

        let (no_gps, has_gps) = (found(&self.gps_no), found(&self.gps_yes));
        if no_gps && !places.is_empty() {
            return fail("地點條件互相矛盾");
        }
        let (mut photo, mut video) = (found(&self.photo), found(&self.video));
        if photo && video {
            return fail("同時問照片和影片");
        }
        if !photo && !video {
            (photo, video) = (text.contains('張'), has(&self.video_unit, &text));
            if photo == video {
                return fail("不知道問照片還是影片");
            }
        }

        let which = |list: &[(&'static str, Regex)], text: &mut String| -> Vec<&'static str> {
            list.iter().filter(|(_, p)| !take(text, p).is_empty()).map(|(d, _)| *d).collect()
        };
        let each = which(&self.each, &mut text);
        let top = has(&self.top, &text);
        take(&mut text, &self.most);
        let (mut limit, mut asked): (Option<String>, _) = (None, vec![]);
        if top {
            for n in take(&mut text, &self.limit) {
                limit = if limit.is_none() { number(&n) } else { Some("-1".into()) };
            }
            asked = which(&self.which, &mut text);
            if limit.is_some() {
                asked.extend(which(&self.which_n, &mut text));
            }
        }
        let mut found = |re: &Regex| !take(&mut text, re).is_empty();
        let (desc, asc) = (found(&self.sort_desc), found(&self.sort_asc));
        let (mut first, last) = (found(&self.first), found(&self.last));
        let mut single = found(&self.first_one);
        first |= single;
        single |= found(&self.single);
        let amount: Vec<Option<String>> = take(&mut text, &self.amount).iter().map(|n| number(n)).collect();

        let rest = self.filler.replace_all(&text.replace([P, T, SEP].map(|s| s.chars().next().unwrap()), "\n"), "").replace('\n', "");
        if !rest.is_empty() {
            return Err(format!("沒對應到「{rest}」"));
        }

        let mut conds = vec![format!("is_video = {}", video as u8)];
        conds.extend(places);
        conds.extend(no_gps.then(|| "latitude IS NULL".into()));
        conds.extend(has_gps.then(|| "latitude IS NOT NULL".into()));
        conds.extend(times.into_iter().flatten().filter(|t| !t.is_empty()));
        let ranked = first || last || !amount.is_empty();
        match kind {
            "計數" => {
                if !each.is_empty() || top || desc || asc || ranked || single {
                    return fail(MISMATCH);
                }
                Ok(format!("SELECT COUNT(*) FROM photos WHERE {};", conds.join(" AND ")))
            }
            "列表" => {
                if !each.is_empty() || top || ranked || single || (desc && asc) {
                    return fail(MISMATCH);
                }
                Ok(listing(&conds, desc, "0"))
            }
            "最早最新" => {
                if !each.is_empty() || top || desc || asc || first == last || amount.len() > 1 || amount.contains(&None) {
                    return fail(MISMATCH);
                }
                if amount.is_empty() && !single {
                    return fail("不知道要幾張");
                }
                Ok(listing(&conds, last, amount.first().and_then(|n| n.as_deref()).unwrap_or("1")))
            }
            _ => {
                let most = kind == "哪個最多";
                let list = if most { &asked } else { &each };
                if list.len() != 1 || top != most || (top && !each.is_empty()) || desc || asc || ranked || limit.as_deref() == Some("-1") {
                    return fail(MISMATCH);
                }
                let (col, alias) = dims(list[0]);
                let (shown, key) = if alias.is_empty() { (col.to_string(), col) } else { (format!("{col} AS {alias}"), alias) };
                if alias.is_empty() {
                    conds.push(format!("{col} IS NOT NULL"));
                }
                let order = if top { format!("n DESC LIMIT {}", limit.filter(|n| n != "0").unwrap_or("1".into())) } else { key.to_string() };
                Ok(format!("SELECT {shown}, COUNT(*) AS n FROM photos WHERE {} GROUP BY {key} ORDER BY {order};", conds.join(" AND ")))
            }
        }
    }
}

/// limit 是 "0" 代表不限張數。
fn listing(conds: &[String], desc: bool, limit: &str) -> String {
    let desc = if desc { " DESC" } else { "" };
    let limit = if limit == "0" { String::new() } else { format!(" LIMIT {limit}") };
    format!("SELECT filename, taken_at FROM photos WHERE {} ORDER BY taken_at{desc}{limit};", conds.join(" AND "))
}
