#!/bin/bash
# Mac 用的啟動檔（Apple 晶片，例如 M4）。用法見 README 的「在 Mac 上使用」。
cd "$(dirname "$0")" || exit 1
stop() { echo; echo "$1"; read -r -p "按 Enter 關閉"; exit 1; }

# 有模型檔就啟用 2B，沒有就是基本版，只用分類器
MODEL=models/photo-sql-v5-q8_0.gguf
if [ -f "$MODEL" ]; then
  SERVER=$(command -v llama-server || ls /opt/homebrew/bin/llama-server 2>/dev/null)
  [ -n "$SERVER" ] || stop "找不到 llama.cpp，請先執行：brew install llama.cpp"
fi

if [ ! -x .venv-mac/bin/python ]; then
  echo "第一次使用，正在準備 Python 環境（需要網路）"
  python3 -m venv .venv-mac && .venv-mac/bin/python -m pip install -q -r requirements.txt || { rm -rf .venv-mac; stop "Python 環境沒有裝好，請看上面的訊息"; }
fi

if [ -f "$MODEL" ]; then
  "$SERVER" -m "$MODEL" --alias photo-sql-v5-q8 --host 127.0.0.1 --port 8000 -ngl 99 -c 2048 -np 1 --jinja >/tmp/photo-sql-model.log 2>&1 &
  trap "kill $! 2>/dev/null" EXIT
  echo "已啟用 2B 模型，它的訊息在 /tmp/photo-sql-model.log"
else
  echo "沒有模型檔，以基本版啟動，只用分類器回答"
fi
echo "關閉這個視窗就會停止服務"
.venv-mac/bin/python app.py --open
