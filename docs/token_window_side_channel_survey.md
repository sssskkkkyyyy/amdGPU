# Token-window identification from TCC counters: literature and first experiment design

Date: 2026-12-31. Scope: first step after the v3 clean-GPU workload fingerprint.
The target here is **token event/window recognition**, not token-content
recovery.

## 1. Working definition

In autoregressive LLM inference:

- prefill processes the whole input prompt in parallel and produces the first
  output token distribution;
- each decode step consumes the previously generated token and produces the
  next token, one step per output token;
- decode is usually memory-bandwidth bound: every step reads model weights and
  a growing KV cache and writes a new KV entry;
- the GPU work of one decode step is therefore a dense memory-activity window,
  repeated once per token.

The likely task is: from a TCC_BUSY/TCC_CYCLE time series, identify each
decode-step memory window and hence the token boundary, token count, token
order/position, decode rate, and prefill/decode transition. It is **not**
initially to recover which word/token ID was produced.

A token is not literally a memory burst; a burst/window is the observable proxy
for one forward pass that generates one token. The mapping must be validated
against victim-side ground truth.

## 2. Relevant literature

### 2.1 Token value vs token position/timing

- **I Know What You Said: Unveiling Hardware Cache Side-Channels in Local
  Large Language Model Inference** (Gao et al., arXiv:2505.06738).
  - Token **value** leakage: embedding is a row lookup `W[token_id]`; a spy
    monitors which row is cache-accessed. This requires fine-grained
    cache-line/set information.
  - Token **position/order** leakage: prefill processes input tokens in a
    dense cluster, while decode phases are serialized one token at a time.
    The paper uses timing intervals and the periodic PSD of decode-phase
    events to separate true token events from noise.
  - Their metric uses CPU cache trace / flush+reload, with embedding rows on
    the CPU. Our TCC_BUSY is a device-level 32-channel L2 busy-cycle counter;
    it is not a row-address cache attack.
  [arXiv](https://arxiv.org/abs/2505.06738)
- **Time Will Tell: Timing Side Channels via Output Token Count in Large
  Language Models** (Zhang, Saileshwar, Lie, arXiv:2412.15431).
  - Recovers output token count from response timing; uses it to infer
    language/class in translation and classification.
  - Motivation for token-boundary/count side channels and their privacy
    impact, but works at network/request timing granularity, not per-token
    hardware windows.
  [arXiv](https://arxiv.org/abs/2412.15431)
- **The Early Bird Catches the Leak: Unveiling Timing Side Channels in LLM
  Serving Systems** (Song et al., arXiv:2409.20002, TIFS).
  - Timing side channels from shared KV cache and semantic cache in serving
    systems; prompt-prefix recovery with token-by-token search.
  - Shows timing/cache-sharing leakage around LLM serving, not the token
    window shape from L2 busy counters.
  [arXiv](https://arxiv.org/abs/2409.20002)

### 2.2 Coarse memory-bandwidth side channels

- **Memory-Bandwidth Side Channels for Input Recovery in Edge-Deployed LLM
  Inference** (DSN-S 2026).
  - Argues prefix-based KV caching turns repeated computation into structured,
    input-dependent memory-access patterns; recovers sensitive prompt
    information from coarse signals such as memory bandwidth and accelerator
    utilization.
  - Closest motivation for using coarse memory signals rather than per-cache-
    line probes.
  [IEEE](https://ieeexplore.ieee.org/document/11664693)
  [Computer Society](https://www.computer.org/csdl/proceedings-article/dsn-s/2026/324600a268/2joOSEjTewg)

- **PAGE404: Breaking GPU Isolation Through Hardware-assisted Page Migration**
  (2026 preprint) includes input/output prompt-length estimation from page
  migration timing, and CUDA kernel fingerprinting from counter-set leakage.
  It is another example of coarse GPU-level telemetry leaking LLM execution
  structure; the signal is not TCC_BUSY.
  [arXiv](https://arxiv.org/html/2610.20962v1)

- **Workload Identification with Physical Side Channels for AI Governance**
  (Gargiulo & Kulp, 2026) records 10 MHz external H200 power traces and
  separates training/inference/non-AI classes with 5-second windows. It shows
  physical GPU-activity traces contain inference-like workload information,
  but its 5 s window is far from per-token boundaries.
  [arXiv](https://arxiv.org/abs/2609.00309)

### 2.3 What is new in our setting

- We use **unprivileged-account, same-host ROCm device counting** of
  `TCC_BUSY`, `TCC_CYCLE`, and `TCC_EA_RDREQ_LEVEL` on MI210 (gfx90a). These
  are L2 cache per-channel busy/clock/read-level counters, not CPU cache-line
  probes.
- We have already validated that these counters separate nine GPU workload
  classes on a clean GPU (v3: busy_only 91.94%, all3 97.00% window, 107/108
  run-level). This shows the counters contain workload/access-pattern
  information; the new question is temporal token-window resolution.
- No direct prior work found yet on per-token window detection from AMD TCC
  counters. This is the plausible novelty, but it must be demonstrated, not
  assumed.

## 3. Threat model and observables

- Same host, same account with GPU access; separate spy/monitor process.
- Monitor uses ordinary-user `rocprofiler` device counting and obtains one
  device-wide aggregate (32 returned TCC positions) per counter; it does not
  assign counters to a process.
- Victim is a single-co-resident LLM inference process on the same GPU.
- Device-wide counters include any other GPU workload: campaign must record
  `amd-smi`, use a free GPU, and include idle baseline traces.
- Observable feature candidates:
  - TCC_BUSY total delta per sample (busy cycles).
  - TCC_BUSY/TCC_CYCLE busy fraction (clock-normalized; TCC_CYCLE can have
    occasional all-zero runs, so guard `cycle > 0`).
  - TCC_EA_RDREQ_LEVEL as a read-concurrency/level feature.
  - 32-channel shape features may also reveal different memory access
    patterns per workload; for token-window detection, temporal total/fraction
    is the primary signal.

## 4. Hypotheses for the token-window experiment

**H1 (prefill/decode transition).** The first prefill forward produces a
larger and/or longer memory-activity burst than a single decode step. The
transition is visible as a change in TCC_BUSY level/shape.

**H2 (per-token windows).** Each decode forward produces a repeatable
high-activity window; with sampling faster than token latency, windows can be
segmentied and aligned to generated tokens. The number of detected windows
should match the generated-token count.

**H3 (normalization/aux counters help).** TCC_BUSY/TCC_CYCLE and/or EA-level
features improve boundary detection over raw TCC_BUSY.

**H4 (scope).** Aggregate TCC counters do not expose which embedding-table
row was accessed, so this experiment does not claim token-text recovery.

## 5. First experiment design

### 5.1 Victim: manual deterministic autoregressive loop

Use a small open LLM that fits comfortably in HBM, e.g. Llama-3.2-1B/3B,
Qwen2.5-1.5B/3B, or Gemma-2-2B, with PyTorch/ROCm and HuggingFace
Transformers if available. Start with one model only.

Avoid `generate()` as the ground-truth source for the first experiment; its
internal scheduling and kernel/synchronization batching obscure per-token
boundaries. Implement a manual loop:

1. tokenize a fixed prompt;
2. run prefill `model(input_ids, use_cache=True)` → first next-token logits;
3. greedy argmax to choose the first token;
4. for each subsequent token:
   - start wall-clock timestamp;
   - run `model(next_token, past_key_values=..., use_cache=True)`;
   - synchronize (`torch.cuda.synchronize()` or HIP equivalent);
   - record end timestamp;
   - greedy argmax, append token;
5. stop at fixed max new tokens or EOS.

Record per token: ordinal, token ID/text, prefill/decode phase, start/end
epoch ns, and host-side total duration. Also record tokenizer/model names,
dtype/quantization, device, batch size, prompt token length, max new tokens,
and whether speculative decoding/batching is disabled. For first data:
`do_sample=False`, batch size 1, no speculative decoding, no quantization
(unless required to fit), fixed prompt length, fixed max new tokens.

The victim process must be a separate process from the monitor. Load the model
and warm up before the labelled generation; record a short idle/prefill/
decode/end period in the same trace where possible.

### 5.2 Monitor collection

Collect `TCC_BUSY,TCC_CYCLE,TCC_EA_RDREQ_LEVEL` in one monitor session per run
using the existing probe; no `--fast-instances`. Sample at 1 ms first; also
test 0.5 ms if token durations are only a few ms and monitor overhead allows.
Use one free GPU, record `amd-smi` before/after, and check monitor log selected
device equals requested device.

### 5.3 Ground truth alignment

All victim timestamps and monitor `epoch_ns` use the host wall clock. Define:

- prefill window: prefill start → prefill end;
- decode window i: decode forward start → end for token i+1;
- token boundary: end of the forward that produced that token (or beginning
  of its forward; define one convention and keep it fixed);
- gaps: intervals between decode windows (host sampling/tokenizer/loop
  overhead).

Expected structure:

```text
model load/warmup | idle | prefill (large burst) | decode 1 | gap | decode 2 | ... | end | idle
```

### 5.4 Analysis stages

**Stage 0 — signal existence.** Compare TCC_BUSY/busy fraction during decode
windows versus gaps/idle using ground-truth labels (AUC, medians). No
segmentation needed. Also compare prefill vs decode windows.

**Stage 1 — window/token detection.** Using only the counter trace (no ground
truth during inference), segment high-activity windows:

- start with threshold + hysteresis or peak detection on smoothed busy fraction;
- try period estimation (autocorrelation / PSD) for a fixed-complexity model;
- then a supervised 1D CNN / gradient-boosted sequence model only if enough
  independent runs exist.

Use leave-one-run-out validation, not random windows from the same run.

**Metrics:**

- token count error (detected vs victim logged);
- token-window precision/recall with matching tolerance (e.g. ±2 ms and
  ±5 ms);
- boundary MAE;
- token-rate error;
- TTFT/prefill boundary error;
- run-level exact count accuracy.

**Stage 2 — robustness.** Repeat with multiple prompts, prompt lengths,
generated lengths, models, and sampling rates. Only later examine concurrent
batches or speculative decoding (which can generate multiple tokens per
iteration and would break the one-window-one-token assumption).

### 5.5 First concrete experiment

Minimal first dataset:

```text
model: one small open LLM, greedy decoding, batch size 1
prompt: fixed prompt, fixed tokenized length
output: 32 or 64 new tokens per run
runs: at least 10 independent process runs
monitor: TCC_BUSY,TCC_CYCLE,TCC_EA_RDREQ_LEVEL at 1 ms
labels: victim token IDs + per-forward start/end timestamps
```

Do not use the 9-class workload fingerprint at this stage: the target is a
temporal segmentation task, not class classification.

## 6. Risks and likely failure modes

1. **Sampling resolution** — if a decode step is shorter than ~2× the monitor
   period, adjacent windows alias or look like one continuous busy plateau.
   Measure token latency first; raise sampling rate if possible.
2. **No gaps between decode steps** — host scheduling may enqueue the next
   step immediately; windows can merge. Ground-truth gaps determine whether
   segmentation is feasible.
3. **Prefill shape is very different** — a large single burst can dwarf decode
   peaks; analyze decode separately after detecting the prefill transition.
4. **Model/runtime effects** — HuggingFace Transformers, vLLM, llama.cpp, or
   quantization produce different kernel timing and can add host gaps.
   Start with one simple manual Transformers loop.
5. **Other GPU tenants** — TCC_BUSY is device-wide. Record `amd-smi`, choose
   an empty GPU, and include idle baseline; do not interpret high idle as an
   LLM signal.
6. **Counter dropouts** — TCC_CYCLE had an all-zero confirmation run. Require
   cycle > 0 for busy-fraction features.
7. **Token content not observable** — do not claim exact token/text recovery
   from aggregate busy counters. Embedding-row cache side channels need
   fine-grained address/cache-line observation.

## 7. Environment preflight to run next

Before writing the victim, confirm on the server:

```bash
python3 - <<'PY'
import importlib.util
for m in ("torch", "transformers", "vllm", "pandas", "numpy"):
    print(m, bool(importlib.util.find_spec(m)))
PY
which python3
ls -d ~/.cache/huggingface/hub/* 2>/dev/null | head
amd-smi
```

If PyTorch is in a separate conda/venv, find that interpreter and use the
same one to load the model and to record token timestamps. If no LLM runtime
is installed, the alternative is a tiny local Transformer with PyTorch, or
llama.cpp/vLLM installed by the user; do not change system Python packages
without asking.

## 8. Short answer to the “token identification” question

The expected first target is **token-window/position recognition**:

```text
memory-access burst windows ↔ one decode-step forward ↔ generated token
```

It is a temporal side-channel segmentation/fingerprint problem. It is not
token-content recovery. The first milestone is to show that TCC_BUSY-based
time series can detect prefill/decode transitions and token windows, then
measure count/boundary accuracy against victim ground truth.
