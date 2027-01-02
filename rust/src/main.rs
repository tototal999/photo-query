//! 照片查詢 Rust 試驗版。
//! 用法：photo-query                                    開啟網頁，資料庫是執行檔旁邊的 photos.db
//!       photo-query serve <photos.db> [--port 8765] [--model-url http://127.0.0.1:8000] [--open]
//!       photo-query scan <photos.db> <照片資料夾> [更多資料夾 ...] [--exclude 資料夾名稱 ...]
//!         匯入照片，重建整個資料庫
//!       photo-query query <photos.db> <問句>
//!       photo-query query <photos.db> < 問句清單.txt      每行一題，每題輸出一行 JSON，只用分類器
mod ask;
mod events;
mod photo;
mod places;
mod router;
mod scan;
mod server;
mod tags;

use rusqlite::{Connection, OpenFlags, types::ValueRef};
use serde_json::{Value, json};
use std::error::Error;
use std::io::BufRead;

fn run(con: &Connection, sql: &str) -> rusqlite::Result<Vec<Value>> {
    let mut stmt = con.prepare(sql)?;
    let n = stmt.column_count();
    let mut rows = stmt.query([])?;
    let mut out = vec![];
    while let Some(r) = rows.next()? {
        let mut row = vec![];
        for i in 0..n {
            row.push(match r.get_ref(i)? {
                ValueRef::Null | ValueRef::Blob(_) => Value::Null,
                ValueRef::Integer(x) => json!(x),
                ValueRef::Real(x) => json!(x),
                ValueRef::Text(x) => json!(String::from_utf8_lossy(x)),
            });
        }
        out.push(Value::Array(row));
    }
    Ok(out)
}

fn query(args: &[String]) -> Result<(), Box<dyn Error>> {
    let con = Connection::open_with_flags(&args[0], OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    let router = router::Router::new(&con, args[0].as_ref())?;
    let answer = |question: &str| -> Result<(), Box<dyn Error>> {
        let r = router.explain(question);
        let rows = r.sql.as_deref().map(|s| run(&con, s)).transpose()?;
        println!("{}", json!({"question": question, "sql": r.sql, "kind": r.kind, "confidence": r.confidence, "why": r.why, "rows": rows}));
        Ok(())
    };
    match args.get(1) {
        Some(q) => answer(q),
        None => std::io::stdin().lock().lines().try_for_each(|q| answer(&q?)),
    }
}

fn start(args: &[String]) -> Result<(), Box<dyn Error>> {
    const PORT: &str = "8765";
    const MODEL: &str = "http://127.0.0.1:8000";
    let option = |name: &str, default: &str| args.iter().position(|a| a == name).and_then(|i| args.get(i + 1)).cloned().unwrap_or(default.into());
    match args.first().map(String::as_str) {
        None => server::run(std::env::current_exe()?.with_file_name("photos.db"), PORT.parse()?, MODEL.into(), true),
        Some("serve") if args.len() > 1 => server::run(std::path::absolute(&args[1])?, option("--port", PORT).parse()?, option("--model-url", MODEL), args.iter().any(|a| a == "--open")),
        Some("scan") if args.len() > 2 => {
            let (folders, exclude) = args[2..].split_at(args[2..].iter().position(|a| a == "--exclude").unwrap_or(args.len() - 2));
            let folders: Vec<_> = folders.iter().map(Into::into).collect();
            scan::run(args[1].as_ref(), &folders, exclude.get(1..).unwrap_or(&[]))
        }
        Some("query") if args.len() == 2 || args.len() == 3 => query(&args[1..]),
        _ => Err("用法：photo-query [serve|scan|query] <photos.db> ...，說明見 README.md".into()),
    }
}

fn main() {
    if let Err(e) = start(&std::env::args().skip(1).collect::<Vec<_>>()) {
        eprintln!("{e}");
        if std::env::args().len() == 1 {
            // 雙擊開啟時，視窗不要馬上關掉，才看得到原因
            println!("按 Enter 關閉");
            let _ = std::io::stdin().read_line(&mut String::new());
        }
        std::process::exit(1);
    }
}
