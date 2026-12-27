"""正式訓練：Qwen3.5-2B 16-bit LoRA。

用法：python train.py v1
adapter 存到 adapters/<名稱>，中途 checkpoint 和紀錄存到 outputs/<名稱>。
"""
from unsloth import FastLanguageModel
from unsloth.chat_templates import train_on_responses_only

import json
import sys
from pathlib import Path

import torch
from datasets import load_dataset
from trl import SFTConfig, SFTTrainer

NAME = sys.argv[1]
OUT = Path("outputs") / NAME
if (Path("adapters") / NAME).exists():
    sys.exit(f"adapters/{NAME} 已存在，請換名稱，避免蓋掉舊結果")
MAX_LEN = 1024
EPOCHS = 4

model, processor = FastLanguageModel.from_pretrained(
    model_name="Qwen/Qwen3.5-2B", max_seq_length=MAX_LEN, load_in_4bit=False, load_in_16bit=True)
tokenizer = getattr(processor, "tokenizer", processor)
model = FastLanguageModel.get_peft_model(
    model, r=8, lora_alpha=8, lora_dropout=0, bias="none",
    target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
    use_gradient_checkpointing="unsloth", random_state=3407)


def load(path):
    ds = load_dataset("json", data_files=path, split="train")
    ds = ds.map(lambda r: {"text": tokenizer.apply_chat_template(r["messages"], tokenize=False)},
                remove_columns=ds.column_names)
    longest = max(len(tokenizer(t)["input_ids"]) for t in ds["text"])
    assert longest <= MAX_LEN, f"{path} 最長 {longest} tokens，答案會被截掉"
    print(f"{path}：{len(ds)} 筆，最長 {longest} tokens")
    return ds


train_data = load("train.jsonl")
STEPS = len(train_data) * EPOCHS  # batch size 1，一步看一筆

trainer = SFTTrainer(
    model=model, processing_class=tokenizer,
    train_dataset=train_data, eval_dataset=load("valid.jsonl"),
    args=SFTConfig(
        dataset_text_field="text", output_dir=str(OUT), max_steps=STEPS,
        per_device_train_batch_size=1, per_device_eval_batch_size=1,
        gradient_accumulation_steps=1,  # Unsloth 預設是 2，會讓輪數加倍
        learning_rate=1e-4, optim="adamw_8bit", warmup_steps=20,
        logging_steps=10, eval_strategy="steps", eval_steps=150,
        save_strategy="steps", save_steps=len(train_data), save_only_model=True,
        report_to="none", dataset_num_proc=1, seed=3407))
trainer = train_on_responses_only(
    trainer, instruction_part="<|im_start|>user\n", response_part="<|im_start|>assistant\n")

labels = trainer.train_dataset[0]["labels"]
print("實際拿來算 loss 的部分：", repr(tokenizer.decode([x for x in labels if x != -100])))

result = trainer.train()
model.save_pretrained(f"adapters/{NAME}")
tokenizer.save_pretrained(f"adapters/{NAME}")
(OUT / "log.json").write_text(json.dumps(trainer.state.log_history, ensure_ascii=False, indent=1), encoding="utf-8")

print("valid loss：", [(x["step"], round(x["eval_loss"], 4)) for x in trainer.state.log_history if "eval_loss" in x])
print(f"顯示記憶體峰值 {torch.cuda.max_memory_reserved() / 1024**3:.2f} GB，共 {result.metrics['train_runtime'] / 60:.1f} 分鐘")
