"""把 adapter 合併回原始模型，存成 16-bit。用法：python merge.py v1"""
import sys
from unsloth import FastLanguageModel
name = sys.argv[1]
model, processor = FastLanguageModel.from_pretrained(f"adapters/{name}", max_seq_length=1024, load_in_4bit=False, load_in_16bit=True)
model.save_pretrained_merged(f"merged/{name}", processor, save_method="merged_16bit")
