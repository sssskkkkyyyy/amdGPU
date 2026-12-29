# GPU fingerprinting literature review and MI210 TCC_BUSY fit

Date: 2026-12-29. Research/design note; no new GPU experiment was run.

## 1. Recommendation in one paragraph

The most suitable fingerprinting target for the MI210 TCC_BUSY monitor is
**co-resident GPU workload/kernel-class fingerprinting from temporal
TCC_BUSY traces**, with a secondary target of **structural kernel-parameter
inference** (memory intensity, occupancy/grid structure, atomic vs streaming
behavior).  Device/GPU-model fingerprinting is a poor fit for TCC_BUSY, and
fine-grained per-cache-set memorygrams or DNN architecture extraction are
stretch goals until kernel-level separability is established.

## 2. What is already known about our signal

- The ROCm MI200 counter documentation describes TCC as the L2 cache per channel
  (`Texture Cache per Channel`) and `TCC_BUSY[n]` as L2 cache busy cycles; `n`
  ranges over 0..31.
  [ROCm MI200 counters](https://rocm.docs.amd.com/en/docs-6.3.1/conceptual/gpu-arch/mi300-mi200-performance-counters.html)
- Our existing TCC work showed that TCC_BUSY is the useful counter; TCC_REQ was
  noisy/abnormal in earlier 10 ms tests and should not be the fingerprint's
  primary feature.
- The device counter monitor is a separate process and can observe a
  co-resident target process under the same-UID/account threat model we already
  tested. It produces 32 returned `VECTOR_SLOT` values per sample.
- Address-to-returned-position mapping is allocation-dependent, so a channel
  index is not guaranteed to be a stable semantic TCC identity. Fingerprint
  features should first be **permutation-invariant** over the 32 channel values;
  a fixed channel-index image model can be tried only after checking stability.

## 3. Relevant literature

### 3.1 Workload/application fingerprinting

- **Spy in the GPU-box: Covert and Side Channel Attacks on Multi-GPU Systems**
  (Dutta et al., ISCA 2023) builds a `memorygram` of cache hits/misses over
  256 L2 sets and time. A CNN classifies six HPC applications (vectorAdd,
  histogram, Black-Scholes, matrix multiplication, quasi-random, Walsh
  transform). The paper reports 99.91% overall accuracy on 7,200 test memorygram
  samples; the harder classes were still 99.75–99.91%. It also uses cache-set
  miss intensity to distinguish hidden-layer sizes of a small MLP.
  [arXiv](https://arxiv.org/abs/2203.15981)
  [ISCA 2023](https://doi.org/10.1145/3579371.3589800)
- **Ghost Arbitration: Mitigating Interconnect Side-Channel Timing Attacks in
  GPU** (Jin et al., MICRO 2024) demonstrates a GPU interconnect timing side
  channel and explicitly discusses fingerprinting kernels from the resulting
  `interconnect-gram`.
  [IEEE](https://ieeexplore.ieee.org/document/10764592)
  [DOI](https://doi.org/10.1109/MICRO61859.2024.00086)
- **SideLink: Exposing NVLink to Covert and Side-Channel Attacks** (Baddour et
  al., SPACE 2024 WIP) collects NVLink latency traces on dual-GPU applications
  and uses a deep FCN for application fingerprinting with 93.1% accuracy.
  A later journal version reports up to 96.2%.
  [Springer](https://link.springer.com/chapter/10.1007/978-3-031-80408-3_2)
- **Rendered Insecure: GPU Side Channel Attacks are Practical**
  (Naghibijouybari et al., CCS 2018) shows GPU performance-counter / resource
  side channels can fingerprint web activity and infer neural-network
  parameters from a CUDA spy.
  [ACM](https://dl.acm.org/doi/10.1145/3243734.3243831)
- **InferNet: Exploiting Aggregate GPU Profiles as Side-Channel for DNN
  Architecture Inference** (Anwar et al.) uses aggregate GPU profiling
  features (kernel calls, memory events, system metrics) to identify DNN
  architectures, reporting up to 100% model extraction on its evaluated
  NVIDIA platforms. It is a useful impact target, but uses richer profile
  features than our 32 TCC_BUSY channels alone.
  [arXiv](https://arxiv.org/abs/2304.03388)
- **PAGE404: Breaking GPU Isolation Through Hardware-assisted Page Migration**
  is a 2026 preprint that reports CUDA kernel fingerprinting from page-migration
  counter-set leakage (about 95% in its results). It illustrates the current
  kernel-fingerprinting direction, but is not the same signal as TCC_BUSY.
  [arXiv](https://arxiv.org/html/2610.20962v1)
- **DRAWN APART: A Device Identification Technique based on Remote GPU
  Fingerprinting** (Laor et al., NDSS 2022) is **device** fingerprinting from
  execution-unit timing, not workload-of-TCC fingerprinting.
  [arXiv](https://arxiv.org/abs/2201.09956)

### 3.2 What those results do and do not imply for us

- L2/interconnect memory activity is known to be highly discriminative for
  workload classes. This directly supports trying TCC_BUSY workload
  fingerprinting.
- The published high accuracies use much richer inputs: 256 cache sets over
  time, detailed cache-set memorygrams, NVLink latency traces, or kernel names
  and API profiles. We have only 32 busy-cycle counters at roughly 1 ms
  resolution and no access to victim code. Expect lower accuracy and
  concentrate first on coarse classes.
- DNN model extraction from aggregate GPU profiles is plausible as a later case
  study, but it is not our first step: with TCC_BUSY alone the signal is a
  memory-activity summary and many DNN layers look similar.

## 4. Fingerprinting targets and their fit

| target | signal requirement | fit with MI210 TCC_BUSY | recommendation |
|---|---|---|---:|
| GPU model/device fingerprint | chip-specific execution-unit timing / manufacturing variation | poor; TCC_BUSY is workload-dependent and only 32 coarse counters | do not start here |
| Application/kernel class | temporal memory/L2 activity pattern | strong fit; same abstraction as memorygram/interconnect-gram | **first target** |
| Structural parameters: memory intensity, grid/occupancy, read/write/atomic mix, working-set size | controlled variation of kernel parameters | strong fit; more mechanistic and potentially more novel | **second target** |
| DNN layer/model family | layer sequence / aggregate GPU profile | possible but harder from TCC_BUSY alone | later case study |
| Process/tenant identity | stable per-process signature | uncertain; device-level counters mix concurrent activity | only after controlled segmentation |
| Website/user activity | scheduler/frame-level activity | possible but needs a browser/GPU coexistence setup | outside current TCC scope |

## 5. Proposed first experiment

### Workload set

Start with small, well-separated HIP/PyTorch kernels, not a huge zoo:

1. vector add / streaming read-write;
2. copy or transpose;
3. reduction or scan;
4. GEMM / matrix multiplication;
5. convolution;
6. histogram with atomics;
7. quasi-random / FFT or another compute-heavy kernel;
8. idle/sham baseline.

These mirror the six-class memorygram study and cover memory-bound,
compute-bound, and atomic behaviors.

### Data collection

- Victim: one kernel per run, separate process, controlled input sizes and
  repeats.
- Monitor: separate `tcc_device_counter_probe` process reading TCC_BUSY with
  32 returned vector slots; sample at 1 ms (or a small sweep 0.5/1/2 ms).
- For each workload collect many independent processes/runs (e.g. 20+), not
  many overlapping windows from one run. Keep a strict train/test split by whole
  run/process and seed.
- Also record an idle baseline and a second workload running concurrently as a
  later robustness test.

### Features

Permutation-invariant features over the 32 channels, computed per time window:

- sum/mean/median/std/max of TCC_BUSY;
- channel-busy distribution: sorted quantiles, top-k share, Gini/entropy,
  number of active channels;
- temporal: autocorrelation, FFT peaks, burst count/duration, duty cycle,
  transition rate, spectral entropy;
- cross-channel correlation summary (correlation matrix singular values).

Only after confirming channel order stability across allocations, try a
32-channel time-series image + 1D/2D CNN. The abstract-level baseline should be
Random Forest / gradient boosting on handcrafted features.

### Metrics and generalization

- Accuracy and macro-F1 for workload class, confusion matrix;
- leave-one-run-out or leave-one-seed-out validation;
- test on unseen input sizes / different grid sizes to separate "which kernel"
  from "how large is the problem";
- idle and interleaved two-workload tests as noise controls.

A reasonable first milestone is multi-class workload accuracy clearly above
chance and a readable confusion structure (memory-bound vs compute-bound vs
atomic). Even a modest but statistically solid result is useful; published
99% numbers are not the expected baseline with 32 bus counters.

## 6. Stronger, more distinctive research question

If plain application fingerprinting is too close to prior memorygram work, turn
it into:

> What execution parameters of a co-resident GPU kernel can be inferred from
> unprivileged per-channel L2 busy counters?

For example, infer number of thread blocks/waves, occupancy, active TCC
footprint, read/write/atomic mix, or working-set size, while keeping the
kernel family fixed. This is more mechanistic and gives a clearer paper story
than "we classified six programs." It also directly reuses our TCC_BUSY
instrumentation and avoids needing a full 256-set cache eviction side channel.

## 7. Limitations and paper wording

- Same-UID/account GPU counter access is what we have demonstrated; do not
  claim cross-tenant access yet.
- Device counters are not per-process attribution. Fingerprinting a mixed
  co-resident workload set is harder.
- TCC_BUSY measures busy cycles, not cache hits/misses or victim data values;
  the fingerprint is behavioral workload information, not key extraction.
- The calibration mapping issue from the covert-channel work is irrelevant to
  fingerprint labels only if features are permutation-invariant; test this.
- No accuracy claim is made until a labeled dataset is collected.
