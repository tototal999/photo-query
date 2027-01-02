# 照片查詢 Rust 版（試用）

把 Python 版的匯入、標籤、事件、網頁服務和分類器改寫成 Rust，編譯後是一個約 21 MB 的執行檔，執行時不用裝 Python。網頁、鄉鎮界線、景點和分類器都包在執行檔裡。

答案和 Python 版相同，不會比較準。2B 模型還是交給 llama.cpp 執行，所以模型回答的速度也一樣。

目前沒有提供編好的執行檔，要自己編譯。

## 編譯

先安裝 [Rust](https://rustup.rs/)（用 1.100.1 編過）。要下載整個專案，因為編譯時會讀上一層資料夾的景點、界線和分類器檔案。

```bash
git clone https://github.com/tototal999/photo-query.git
cd photo-query/rust
cargo build --release
```

執行檔在 `target/release/`，Windows 是 `photo-query.exe`。

開發時是在 Linux 編出 Windows 版，沒有在 Windows 上直接編過。在 Ubuntu 的做法：

```bash
sudo apt install gcc-mingw-w64-x86-64
rustup target add x86_64-pc-windows-gnu
cargo build --release --target x86_64-pc-windows-gnu
```

## 使用

1. 把執行檔放進一個空資料夾，雙擊開啟。瀏覽器會打開 `http://127.0.0.1:8765`。
2. 按右上角「選擇照片資料夾」匯入。照片只會讀取，不會修改或搬動。

Python 版也用 8765 埠，兩版不能同時開。網頁標題有「Rust 試用版」的就是這一版。

執行檔旁邊可以放這些檔案，沒有放也能用：

| 檔案 | 沒有放的時候 |
| --- | --- |
| `landmarks.csv`、`attractions.csv` | 用內建的景點 |
| `標籤設定.txt` | 只貼「截圖」，不貼其他自動標籤 |
| `models/photo-sql-v5-q8_0.gguf` 和 `llama.cpp/llama-server.exe` | 以基本版執行，只回答常見問法 |

兩個模型檔案都在時，2B 模型會自動啟動，狀態列先顯示「2B 模型載入中」，載入完會出現模型名稱。程式關閉時，它啟動的模型也會一起關。如果 8000 埠已經有程式在執行，就直接使用那一個，也不會去關它。

匯入後會在執行檔旁邊產生 `photos.db`、`photos.prev.db`、`tags.db`、`event_names.json`，內容包含照片的位置和路徑，分享資料夾前要先移除。

也可以從命令列執行：

```text
photo-query serve <photos.db> [--port 8765] [--model-url http://127.0.0.1:8000] [--open]
photo-query scan <photos.db> <照片資料夾> ... [--exclude 資料夾名稱 ...]
photo-query query <photos.db> <問句>
```

`scan` 每次都會重建整個資料庫。`query` 只用分類器，輸出 JSON。

## 測試到哪裡

和 Python 版逐項比對：

| 項目 | 結果 |
| --- | --- |
| 分類器，五份考卷 340 題 | SQL、判斷和查詢結果全部相同 |
| 匯入約 2,900 張合成照片 | 每張資料表全部相同 |
| 匯入一萬多個真實檔案 | 時間、座標、地名、景點、自動標籤全部相同。裡面沒有重複的照片，重複照片只用合成照片測過 |
| 網頁服務，約 990 個要求 | 除了刻意改過文字的首頁，全部相同。縮圖有細微的像素差 |

在 Windows 上，開啟程式、查詢、看縮圖和自動載入 2B 模型已確認可用。下面三項還沒在 Windows 上確認，只在 Linux 上用 Wine 測過，模型用的是假的：

- 由 2B 模型回答問題
- 從網頁選資料夾並匯入
- 關閉視窗時模型一起結束

重跑比對要有 Python 版的環境，再加上 `Pillow` 和 `pillow-heif`，在 `rust/` 裡執行：

```bash
python tests/compare.py .. - target/release/photo-query
python tests/test_scan.py .. target/release/photo-query
python tests/test_server.py .. target/release/photo-query
```

## 和 Python 版不同的地方

- 選資料夾的視窗只有 Windows 有。Mac 和 Linux 要直接貼上路徑，Mac 版也還沒編譯過。
- 2B 模型由程式自己啟動，不用 `start_ui.bat`。
- 「最近十十天」這種寫錯的數字，Python 版會出錯，這版回答看不懂。
