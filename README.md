# photo-query 照片查詢

[English](README.en.md)

手機裡有一萬多張照片，要找某一次出遊的照片很花時間。這個專案讓你在自己的電腦上直接用中文問，例如「去年在墾丁拍了幾張照片」。

![台灣地圖：依縣市和景點看照片](docs/map.png)

照片的時間和地點存進本機的 SQLite，分類器和本機小模型只負責把中文問題轉成 SQL，查詢由資料庫執行，結果顯示在瀏覽器。照片、資料庫和問題都不會傳到外部服務。

**6 GB 顯示卡的筆電就能訓練這個模型。** 它在一台 RTX 4050 6 GB 的 Windows 筆電上訓練，再到 Mac M4（16 GB）上執行和測試。作者也在同樣是 16 GB 的 Mac M4 上訓練過其他專案的模型。第一版只用 300 題，練不到 10 分鐘，100 題考卷從 9 分變成 95 分。目前用的是第五版，成績見「[模型](#模型)」。

## 目前狀態

- 早期版本，介面與說明為繁體中文，地名只涵蓋台灣。
- 不放模型檔也能提問，這是基本版，只回答常見問法，其他顯示「無法判斷」。
- 模型檔要另外從 [Hugging Face](https://huggingface.co/tototal999/photo-sql-v5-gguf) 下載，約 2.1 GB。放進 `models/` 就會自動啟用。
- 自動化測試只涵蓋一部分問句（`python tests/test_questions.py`），其他改動要手動驗證。待辦事項在 [plan.md](plan.md)。

## 功能

- 匯入資料夾裡的 HEIC、JPEG、PNG、GIF、WebP 照片，以及 MOV、MP4 影片，讀取拍攝時間和座標。
- 用座標比對縣市、鄉鎮市區和景點。
- 用中文提問，例如「在日月潭拍了幾張照片」「哪個縣市拍最多」。
- 台灣地圖：標出照片所在的縣市和景點，右邊列出各縣市的張數。點縣市可以放大，點景點可以看那裡的照片，不需要模型。
- 問「幾張」時，數字下面會列出那些照片，最多 500 張。
- 照片標籤：匯入時依 `標籤設定.txt` 自動貼，規則可以是特定日子、農曆節日或資料夾名稱，截圖會自動貼上「截圖」。也可以整個事件一起貼，或選幾張照片貼。
- 用 `#` 查標籤，例如「#家人」「#家人 去年拍了幾張」。標籤前面加 `-` 或「不要」就是排除，例如「去年拍了幾張 -#截圖」。
- 內容完全相同的照片只算一張，不會刪除檔案。
- 事件相簿：依拍攝時間和地點把照片分成事件，一個事件至少 5 張照片、一張封面，名稱可以改。
- 搜尋事件：輸入事件名稱裡的字，例如把某個事件改名為「小明慶生」後搜「慶生」。輸入「2025回顧」會列出那一年的所有事件。這兩種都不需要模型。

![事件相簿：一個事件一張封面](docs/events.png)

兩張畫面都用程式畫的圖片和虛構的時間、地點拍攝，狀態列的模型名稱是示意。

## 安裝

需要 Python 3.12 以上。

### Mac（Apple 晶片）

```bash
brew install llama.cpp python
git clone https://github.com/tototal999/photo-query.git
cd photo-query
mkdir -p models
curl -L -o models/photo-sql-v5-q8_0.gguf https://huggingface.co/tototal999/photo-sql-v5-gguf/resolve/main/photo-sql-v5-q8_0.gguf
bash start_ui.command
```

### Windows（x64）

1. 安裝 [Python](https://www.python.org/downloads/)，勾選「Add python.exe to PATH」。
2. 下載本專案。
3. 從 [llama.cpp Releases](https://github.com/ggml-org/llama.cpp/releases) 下載 Windows x64 版，解壓縮到專案的 `llama.cpp` 資料夾，讓 `llama.cpp\llama-server.exe` 存在。
4. 下載[模型檔](https://huggingface.co/tototal999/photo-sql-v5-gguf/resolve/main/photo-sql-v5-q8_0.gguf)，在專案裡新增 `models` 資料夾，把檔案放進去，讓 `models\photo-sql-v5-q8_0.gguf` 存在。
5. 雙擊 `start_ui.bat`。

第一次啟動會下載 Python 套件，需要網路。模型只要下載一次，少了它會以基本版啟動。

### 不用啟動檔

Mac：

```bash
python3 -m venv .venv-mac
.venv-mac/bin/pip install -r requirements.txt
.venv-mac/bin/python app.py --open
```

Windows：

```bat
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python app.py --open
```

瀏覽器會打開 `http://127.0.0.1:8765`。按右上角「選擇照片資料夾」就能匯入。

### Rust 試用版

`rust/` 是同一個程式的 Rust 版，編譯後只有一個執行檔，執行時不用裝 Python，答案和 Python 版相同。目前要自己編譯，主要在 Windows 上試用，還沒有 Mac 版。做法和還沒測的項目見 [rust/README.md](rust/README.md)。

## 運作方式

1. `photos_to_sqlite.py` 讀照片的時間和座標，比對行政區與景點，寫入 `photos.db`。
2. `router.py` 的分類器先判斷句型，再用規則抽出時間、地點、照片或影片，套 SQL 模板。信心低於門檻，或問句裡有沒對應到的字，就不回答。
   問句裡的凌晨、上午、中午、下午、晚上，還有 `#` 標籤，由 `app.py` 先篩出照片，再回答剩下的問句。
3. 分類器不回答的，`app.py` 把問題和 `system_prompt.txt` 送給本機的 llama.cpp（埠 8000），由模型寫一句 `SELECT`。沒有模型時顯示「無法判斷」。兩種 SQL 都由 `app.py` 以唯讀方式執行，只准讀 `photos` 表，約 5 秒中斷，最多 500 筆。
4. 網頁（埠 8765）顯示結果。兩個服務都只開在 `127.0.0.1`。

| 檔案 | 用途 |
| --- | --- |
| `app.py`、`web/` | 網頁服務與介面 |
| `photos_to_sqlite.py` | 匯入照片 |
| `events.py` | 把照片分成事件、保存事件名稱 |
| `tags.py`、`標籤設定.txt` | 照片標籤、匯入時自動貼的規則 |
| `router.py`、`classifier.json`、`towns.txt` | 分類器、它的權重、鄉鎮市區名稱 |
| `train_classifier.py`、`valid_router.jsonl`、`compare_router.py` | 訓練分類器、調門檻的題目、和 2B 比較 |
| `fake_db.py`、`gen_data.py` | 產生假資料庫和訓練題 |
| `train.py`、`merge.py`、`serve.py`、`learn.py` | 訓練、合併、在 WSL 試用模型、查看訓練資料 |
| `eval.py`、`check_test.py`、`test.jsonl` 到 `test5.jsonl` | 評分程式、考卷檢查和五份考卷 |
| `attractions.csv`、`town_boundary/`、`web/taiwan.json` | 地名與地圖資料 |
| `rust/` | Rust 試用版 |
| `docs/` | README 的畫面截圖 |
| `landmarks.csv` | 自訂景點與半徑，附 10 個知名景點 |

### 分類器怎麼判斷

分類器看句子裡的字，判斷你在問哪一種問題。時間和地點由固定規則抽取，SQL 由模板組成。以「去年在台南拍了幾張照片」為例：

1. **抽條件**：規則先抽走「去年」和「台南」，句子變成「〔時間〕在〔地點〕拍了幾張照片」。換成別的年份或縣市，句型還是同一種。
2. **切成小塊**：把句子切成 1 到 3 個字的片段，例如「幾」「幾張」「拍了幾」。
3. **加分**：每個片段對 6 種類別各有一個分數，全部加起來。例如「幾」對「計數」加 0.90 分，「最多」對「哪個最多」加 0.89 分。
4. **換成信心**：總分換算成機率，這題是「計數」95%。低於門檻 40% 就轉交。6 種類別是計數、列表、最早最新、分組統計、哪個最多，以及「轉交」。
5. **檢查剩下的字**：時間、地點和常用字都抽走後，句子裡還有字就轉交。「去年在東瀛拍了幾張照片」有 89% 的信心是計數，但剩下「東瀛」，直接回答會變成去年的總數，所以不回答。
6. **套模板**：填入去年和台南，組出 SQL。

第 3 步的分數是訓練出來的。`train_classifier.py` 用 825 題練習題調整 2,276 個片段的分數，方法是 scikit-learn 的邏輯迴歸，用 CPU 就能訓練，訓練和使用時都不呼叫 LLM。練習題由 `gen_data.py` 用固定句型套上地名和時間產生。

| | 分類器 | 2B 模型 |
| --- | --- | --- |
| 做法 | 從 6 類選 1 類 | 逐字寫出 SQL |
| 大小 | 約 130 KB | 約 2.1 GB |
| 沒教過的問法 | 轉交 | 會嘗試寫，可能寫錯 |

五份考卷共 340 題，答對題數是只用分類器 210、只用 2B 330、兩個都用 331。分類器自己回答的 163 題沒有答錯；它的 210 題裡，另外 47 題是本來就查不到、它也沒有回答。抽取規則是看過考卷後寫的，分數可能偏高。

重新訓練分類器：

```bash
pip install scikit-learn
python fake_db.py
python gen_data.py
python train_classifier.py
```

延伸閱讀：

- [Google 機器學習速成課程：邏輯迴歸](https://developers.google.com/machine-learning/crash-course/logistic-regression?hl=zh-tw)（繁體中文）：分數怎麼變成機率、怎麼訓練。
- [scikit-learn：Working With Text Data](https://scikit-learn.org/1.3/tutorial/text_analytics/working_with_text_data.html)（英文，1.3 版）：怎麼把句子切成片段再訓練分類器。它用的分類方法不同，流程相近。
- [Hybrid intent classification](https://avchauzov.github.io/blog/2025/hybrid-intent-classification)（英文）：小分類器先答，信心低才交給 LLM。

### 自訂景點

`landmarks.csv` 每行一個景點，照片落在半徑內就會標上名稱。半徑單位是公里，改完要重新匯入。內附的 10 個座標是概略位置：

```csv
name,latitude,longitude,radius_km
台北101,25.0339,121.5645,0.3
```

## 隱私

匯入後會產生下列檔案，內含照片的位置、路徑、你取的事件名稱，或你貼的標籤。它們已列在 `.gitignore`，把資料夾分享給別人前也要先移除：

- `photos.db`、`photos.prev.db`
- `event_names.json`
- `tags.db`

`標籤設定.txt` 會隨程式一起公開，沒有列在 `.gitignore`。寫了家人生日或資料夾名稱以後，不要把它提交或分享出去。

## 已知限制

- 國外照片沒有地名。
- 沒有拍攝時間的照片不會出現在事件相簿。
- 影片的拍攝時間只從 `YYYYMMDD_HHMMSS` 開頭的檔名取得。
- 影片沒有分段傳送，大檔案可能很慢，Safari 可能無法播放（未實測）。
- 照片搬到別的資料夾後，改過的事件名稱和手動貼的標籤會對不回來。
- 標籤只貼在照片上，影片沒有標籤，也不檢查重複。
- 沒有相機資訊的 PNG 都會貼上「截圖」，下載的圖片也會算進去。
- 一次只能問一個時段。「週末下午」這類時段加上其他條件、要由模型回答的問題，只用假的模型服務測過，還沒有用真的模型測。
- 看不到照片內容，「有貓的照片」這類問題會回答不支援。

## 模型

模型檔在 [tototal999/photo-sql-v5-gguf](https://huggingface.co/tototal999/photo-sql-v5-gguf)，以 [Qwen3.5-2B](https://huggingface.co/Qwen/Qwen3.5-2B)（Apache-2.0）做 LoRA 微調，格式是 GGUF Q8_0，約 2.1 GB。訓練題 825 題、驗證題 105 題，都由 `gen_data.py` 產生，不含真實照片資料。

### 成績

模型的 SQL 和標準 SQL 都在 `fake_db.py` 產生的假資料庫執行，結果相同才算對。

| 考卷 | v5（量化後） |
| --- | --- |
| `test.jsonl` 一般 | 100/100 |
| `test2.jsonl` | 57/60 |
| `test3.jsonl` 景點 | 59/60 |
| `test4.jsonl` 日期 | 59/60 |
| `test5.jsonl` 總數與節日 | 55/60 |

合計 330/340。同一份 `test.jsonl`，沒有訓練過的 Qwen3.5-2B 是 9/100，第一版（v1）是 95/100。

看這些數字時要注意兩點：

- 同幾份考卷在各版本之間重複使用，v4 考過 `test5.jsonl` 之後才訓練 v5，所以分數可能偏高。
- `test3.jsonl` 有 17 題的座標在評分後改成約略值，標準答案沒有變。

考卷裡的人物、生日和情境都是測試用的虛構內容。

### 重新評分

先啟動模型服務（埠 8000），再執行：

```bash
python eval.py v5 --test test.jsonl
```

結果存到 `results/v5.json`。

### 重做訓練

需要 NVIDIA 顯示卡和 [Unsloth](https://github.com/unslothai/unsloth)。v5 用的是 RTX 4050 6 GB，訓練約 25 分鐘。這裡的訓練程式只在這張顯示卡上跑過，沒有在 Mac 上試過。

```bash
python fake_db.py
python gen_data.py
python train.py v5
python merge.py v5
```

最後用 llama.cpp 的 `convert_hf_to_gguf.py` 把 `merged/v5` 轉成 GGUF：

```bash
python convert_hf_to_gguf.py merged/v5 --outtype q8_0 --outfile models/photo-sql-v5-q8_0.gguf
```

## 參與

回報問題或送出修改前請看 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 授權

程式碼採 [MIT License](LICENSE)。內附資料依[政府資料開放授權條款第 1 版](https://data.gov.tw/license)釋出，不適用 MIT：

- `attractions.csv`：交通部觀光署，[景點 - 觀光資訊資料庫](https://data.gov.tw/dataset/7777)，只保留名稱與座標，取得日期未記錄。
- `town_boundary/town.zip`：內政部國土測繪中心，2025 年，[鄉鎮市區界線（TWD97 經緯度）](https://data.gov.tw/dataset/7441)，版本 1140318，只保留 shp、shx、dbf。
- `web/taiwan.json`：由內政部國土測繪中心的行政區界線資料轉製。
