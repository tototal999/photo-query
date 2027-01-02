# photo-query

[繁體中文](README.md)

Finding one trip among more than ten thousand phone photos takes time. This project lets you ask about your own photos in Traditional Chinese, entirely on your own computer.

![Taiwan map: browse photos by county and attraction](docs/map.png)

Photo times and locations are stored in a local SQLite database, a small classifier turns common questions into SQL and an optional local model handles the rest, and the results open in your browser. No photo, database or question is sent to an external service.

## Status

- Early version. The interface is in Traditional Chinese and place names cover Taiwan only.
- The model file is a separate download of about 2.1 GB from [Hugging Face](https://huggingface.co/tototal999/photo-sql-v5-gguf). It is optional. Without it, the app answers common questions only and shows 「無法判斷」 (cannot tell) for the rest.
- Automated tests cover only some questions (`python tests/test_questions.py`). The to-do list is in [plan.md](plan.md) (Chinese).

## Features

- Imports HEIC, JPEG, PNG, GIF and WebP photos and MOV and MP4 videos from a folder.
- Matches GPS coordinates to counties, townships and attractions in Taiwan.
- Answers questions in Chinese by generating a read-only SQL query.
- Lists the matching photos under the number when you ask how many, up to 500.
- Tags photos on import using rules in `標籤設定.txt` (dates, lunar holidays, folder names), and lets you add, remove, rename and merge tags. Query them with `#`, for example `#家人 去年拍了幾張`. Put `-` or `不要` before a tag to exclude it, for example `去年拍了幾張 -#截圖`.
- Counts files with identical content once. No file is deleted.
- Shows a map of Taiwan with the counties and attractions where photos were taken. Click a county to zoom in, or an attraction to see its photos.
- Groups photos into events by time and place. Event names can be edited and searched, and typing a year plus 回顧 (for example `2025回顧`) lists that year's events.

![Event albums: one cover per event](docs/events.png)

Both screenshots use computer-drawn pictures with made-up times and places. The model name in the status line is illustrative.

## Run

Requires Python 3.12 or later. On a Mac with Apple silicon:

```bash
brew install llama.cpp python
git clone https://github.com/tototal999/photo-query.git
cd photo-query
mkdir -p models
curl -L -o models/photo-sql-v5-q8_0.gguf https://huggingface.co/tototal999/photo-sql-v5-gguf/resolve/main/photo-sql-v5-q8_0.gguf
bash start_ui.command
```

To run without the model, replace everything after `git clone` with:

```bash
cd photo-query
python3 -m venv .venv-mac
.venv-mac/bin/pip install -r requirements.txt
.venv-mac/bin/python app.py --open
```

See the [Chinese README](README.md) for Windows.

## Rust version (trial)

`rust/` is a port of the same program. It compiles to a single executable that runs without Python and gives the same answers as the Python version. You have to build it yourself. It has been tried on Windows, and there is no Mac build yet. See [rust/README.md](rust/README.md) (Chinese).

## Privacy

`photos.db`, `photos.prev.db`, `event_names.json` and `tags.db` are created on your computer and contain photo paths, locations, event names or tags. They are listed in `.gitignore`. Remove them before you share the folder. `標籤設定.txt` is tracked by git, so do not commit it after adding birthdays or folder names.

## Model

Fine-tuned from [Qwen3.5-2B](https://huggingface.co/Qwen/Qwen3.5-2B) (Apache-2.0) with LoRA, in GGUF Q8_0 format, about 2.1 GB. The training data is synthetic and contains no real photo data. The generator, training scripts and five test sets are included.

The quantized v5 model answers 330 of 340 test questions correctly, and 100 of 100 on `test.jsonl`, where the base model scores 9 of 100. A laptop with a 6 GB GPU is enough to train it. The model was trained on Windows and tested on a Mac M4 with 16 GB of memory. The author has also trained models for other projects on a 16 GB Mac M4, but the training scripts here have only been run on the RTX 4050. The first version, trained on 300 questions in under 10 minutes on a laptop with an RTX 4050 (6 GB), scored 95 of 100. The test sets were reused between versions, so the scores may be optimistic. People, birthdays and situations in the test sets are fictional.

## License

Code is under the [MIT License](LICENSE). The bundled data comes from Taiwan's Tourism Administration and the National Land Surveying and Mapping Center under the [Open Government Data License, version 1.0](https://data.gov.tw/license). The [Chinese README](README.md) lists each source.
