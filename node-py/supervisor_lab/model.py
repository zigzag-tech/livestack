"""The language model as a supervisor: text in, one short line out."""
import os

import torch
from transformers import AutoModelForCausalLM, AutoTokenizer

HEAD = "You supervise GPU memory. Answer with one line of commands, or none.\n"


def load(name, device=None, dtype=None):
    device = device or ("cuda" if torch.cuda.is_available() else "cpu")
    if device == "cuda" and os.environ.get("LAB_GIB"):
        # The broker trusts a job to stay within its share: fail here rather than crowd out others.
        # CUDA's own context (about 0.6 GiB) is outside PyTorch's count.
        total = torch.cuda.get_device_properties(0).total_memory / 2**30
        torch.cuda.set_per_process_memory_fraction((float(os.environ["LAB_GIB"]) - .6) / total)
    tok = AutoTokenizer.from_pretrained(name)
    tok.pad_token = tok.pad_token or tok.eos_token
    # Full-precision weights: small updates vanish in bfloat16. autocast() does the fast arithmetic.
    m = AutoModelForCausalLM.from_pretrained(name, dtype=dtype or torch.float32)
    return tok, m.to(device)


def autocast(m):
    return torch.autocast(m.device.type, torch.bfloat16, enabled=m.device.type == "cuda")


def prompt(obs: str) -> str:
    return HEAD + obs + "\n=> "


@torch.no_grad()
def write(tok, m, observations, sample=False, n=1, temperature=1.0):
    """n lines per observation. Free text: commands.apply() rejects whatever is not a command."""
    tok.padding_side = "left"
    b = tok([prompt(o) for o in observations], return_tensors="pt", padding=True).to(m.device)
    kw = dict(do_sample=True, temperature=temperature, num_return_sequences=n) if sample else dict(do_sample=False)
    with autocast(m):
        y = m.generate(**b, max_new_tokens=40, pad_token_id=tok.pad_token_id, eos_token_id=tok.eos_token_id, **kw)
    return [t.split("\n")[0].strip() for t in tok.batch_decode(y[:, b.input_ids.shape[1]:], skip_special_tokens=True)]


def batch(tok, pairs, device):
    """Token ids and labels; only the answer is learned."""
    xs = []
    for obs, line in pairs:
        a = tok(prompt(obs)).input_ids
        b = tok(line, add_special_tokens=False).input_ids + [tok.eos_token_id]
        xs.append((a + b, [-100] * len(a) + b))
    n = max(len(x) for x, _ in xs)
    ids = torch.tensor([x + [tok.pad_token_id] * (n - len(x)) for x, _ in xs], device=device)
    lab = torch.tensor([y + [-100] * (n - len(y)) for _, y in xs], device=device)
    att = torch.tensor([[1] * len(x) + [0] * (n - len(x)) for x, _ in xs], device=device)
    return ids, att, lab


def logp(m, ids, att, lab):
    """Log-probability of each answer."""
    y = lab[:, 1:]
    row, col = (y != -100).nonzero(as_tuple=True)
    with autocast(m):                               # scores only where there is an answer: far less memory
        h = m.base_model(input_ids=ids, attention_mask=att).last_hidden_state[row, col]
        z = m.get_output_embeddings()(h)
    got = z.float().log_softmax(-1).gather(-1, y[row, col][:, None])[:, 0]
    return torch.zeros(len(ids), device=got.device).index_add(0, row, got)
