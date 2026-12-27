"""在 WSL 開一個本機模型服務（OpenAI 相容格式），給 eval.py 呼叫。

用法：python serve.py [adapter 資料夾] [--port 8000]
不給 adapter 就是未訓練的原始模型。只在 127.0.0.1 開啟，每題都用固定答案（不抽樣）。
"""
import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ap = argparse.ArgumentParser()
ap.add_argument("model", nargs="?", default="Qwen/Qwen3.5-2B")
ap.add_argument("--port", type=int, default=8000)
args = ap.parse_args()

try:  # 先占連接埠再載入模型，避免同時開兩個服務、把顯示記憶體用光
    server = ThreadingHTTPServer(("127.0.0.1", args.port), BaseHTTPRequestHandler)
except OSError:
    raise SystemExit(f"連接埠 {args.port} 已被占用，可能已有另一個模型服務，請先關掉它")

from unsloth import FastLanguageModel

import torch

model, processor = FastLanguageModel.from_pretrained(
    model_name=args.model, max_seq_length=1024, load_in_4bit=False, load_in_16bit=True)
tokenizer = getattr(processor, "tokenizer", processor)
FastLanguageModel.for_inference(model)
LOCK = threading.Lock()  # 一次只算一題，但忙碌時仍能回報狀態
END = tokenizer.convert_tokens_to_ids("<|im_end|>")


def answer(messages, max_tokens):
    text = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True, enable_thinking=False)
    ids = tokenizer(text, return_tensors="pt", add_special_tokens=False).to(model.device)
    with torch.inference_mode():
        out = model.generate(**ids, max_new_tokens=max_tokens, do_sample=False,
                             eos_token_id=END, pad_token_id=tokenizer.pad_token_id)
    new = out[0][ids["input_ids"].shape[1]:]
    finish = "stop" if len(new) and new[-1].item() == END else "length"
    return tokenizer.decode(new, skip_special_tokens=True), finish


class Handler(BaseHTTPRequestHandler):
    def reply(self, code, body):
        data = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.reply(200, {"object": "list", "data": [{"id": args.model}]})

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        try:
            with LOCK:
                text, finish = answer(req["messages"], req.get("max_tokens", 300))
        except Exception as e:
            return self.reply(500, {"error": repr(e)})
        self.reply(200, {"model": args.model, "choices": [
            {"index": 0, "finish_reason": finish, "message": {"role": "assistant", "content": text}}]})

    def log_message(self, *a):
        pass


print(f"模型服務已啟動：{args.model}，http://127.0.0.1:{args.port}", flush=True)
server.RequestHandlerClass = Handler
server.serve_forever()
