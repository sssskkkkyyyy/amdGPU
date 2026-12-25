# Covert-channel synchronization: literature survey and implications for the MI210 TCC_BUSY channel

Date: 2026-12-25. This is a literature/method survey only; no new GPU
experiments were run.

## Bottom line

The literature uses synchronization at several different layers. In
microarchitectural covert-channel papers the dominant convention is **not** a
long per-frame preamble: it is either

1. an assumed shared high-resolution clock with a pre-agreed start time, or
2. a start event/out-of-band setup, followed by payload slots.

A separate group of robust channels handles synchronization errors explicitly
using framing, request-to-send, sequence numbers, or self-synchronizing line
codes. These papers make the cost visible; they do not call it free.

For our MI210 channel, the 528-slot one-hot pilot and the 32-slot coded pilot
are **calibration**, not slot synchronization. They estimate which returned
`VECTOR_SLOT` belongs to each lane and what threshold separates busy from idle.
They do not tell the receiver where slot 0 begins. Our recent failures therefore
have three different causes:

- `max_begin_drift` / victim slot lateness: process-start and host-scheduling
  jitter over long runs;
- coded-calibration position inversion at 4 lanes (payload-label oracle shows
  the wrong positions);
- coded-calibration threshold mismatch even when the positions are right (4-lane
  r01).

The first is an experiment/harness synchronization problem. The last two are
channel calibration problems. They should not be reported as one "sync scheme".

## 1. Synchronization in the literature: a taxonomy

### 1.1 Shared high-resolution clock plus an agreed future start time

This is the most common assumption in same-host microarchitectural channels.

- Xu et al., *New Covert and Side Channels Based on Retirement* (arXiv
  2307.12486, 2023), Section IV-B-1: sender and receiver use `rdtsc` to read the
  timestamp counter and compute a future `TimeStart` from a reserved interval
  `RT`; from that time both advance by the symbol period. The abstraction is a
  global time axis, not a training sequence.
  [Paper](https://arxiv.org/abs/2307.12486)
- Gast et al., *Remote Scheduler Contention Attacks* (arXiv 2404.07042; FC 2024
  extended version), Section 6.3: the time-sliced bit protocol "continuously
  transmits the same bit over a time slice, with a shared clock for
  synchronization"; in the browser implementation they use `Date.now` only for
  start/end of a time slice, not for measurements.
  [Paper](https://arxiv.org/abs/2404.07042)
- The classical network timing channel of Cabuk et al., *IP Covert Timing
  Channels: Design and Detection* (ACM CCS 2004), also starts with event-clock
  synchronization and discusses schemes to preserve/resynchronize it.
  [Paper](https://dl.acm.org/doi/10.1145/1030083.1030108)

Typical properties: little or no per-payload overhead; the synchronization
assumption is stated in the threat model; payload capacity is measured without a
long preamble.

### 1.2 Out-of-band start, NTP/PTP, or a pre-agreed time

Network covert timing channels cannot share an `rdtsc` value. They commonly use
NTP/PTP or an a priori agreed start time:

- Krösche et al., *I DPID It My Way! A Covert Timing Channel in Software-Defined
  Networks* (IFIP Networking 2018), Sections 3.1-3.2: sender and receiver use the
  same NTP time server; they agree a priori on start times, receive over fixed
  intervals `Delta`, and use a frame Start-of-Frame bit. The paper explicitly
  separates synchronization from frame start/end signalling.
  [Paper](https://ar5iv.labs.arxiv.org/html/2403.01878)
- Block and Noubir, *Return of the Covert Channel, Data Center Style* (CCSW
  2015), characterize clock-synchronization drift and channel tolerance to clock
  skew; their channel compensates for skew rather than assuming it away.
  [Paper](https://dl.acm.org/doi/abs/10.1145/2808425.2808433)
- An explicit initial synchronization signal can also be anchored once at
  connection startup; relative timing pointers then reuse that initial reference
  point. This is common in network-timing work.
  [Example result](https://www.sciencedirect.com/science/article/pii/S221421262600061X)

For same-host processes, NTP is unnecessary; the same monotonic clock and a
shared start barrier are a much stronger and simpler version of this model.

### 1.3 Framing, start-of-frame, sequence numbers, and request-to-send

When the symbol grid is unreliable, robust designs stop treating the channel as
a memoryless bit pipe.

- Maurice et al., *Hello from the Other Side: SSH over Robust Cache Covert
  Channels in the Cloud* (NDSS 2017), is the key cache-channel example. It shows
  that standard ECC cannot be applied directly because system activity produces
  insertions/deletions and hence synchronization errors. Its robust channel
  borrows wireless-style framing, request-to-send/resend, sequence numbers, and
  a Berger error-detection code. The authors' slides describe the
  request-to-send scheme and Berger framing; the paper reports an error-free high
  throughput channel under cloud noise.
  [NDSS page](https://www.ndss-symposium.org/ndss2017/ndss-2017-programme/hello-other-side-ssh-over-robust-cache-covert-channels-cloud/)
  [Paper PDF](https://www.ndss-symposium.org/wp-content/uploads/2017/09/ndss2017_06A-1_Maurice_paper.pdf)
- In the SDN timing channel above, a Start-of-Frame bit is inserted per frame
  even though clocks are assumed synchronized. This separates "clock exists"
  from "message boundary exists." [Paper](https://ar5iv.labs.arxiv.org/html/2403.01878)

This is the right branch when scheduling can drop or shift symbols. It adds real
overhead (frame bits, ACKs, retransmissions), which the paper counts.

### 1.4 Self-synchronizing encodings (no shared timer)

If no shared clock is available, several papers use the data itself to carry
clock information.

- Zhang et al., *(M)WAIT for It: Bridging the Gap between Microarchitectural and
  Architectural Side Channels* (USENIX Security 2023), Section 5: the "time-less"
  cross-core covert channel uses no timer and no agreed synchronization; the
  sender/receiver do not need to agree on a common start or slot boundary. It
  uses Manchester encoding (self-clocking transitions), as used in NFC/RFID/
  consumer IR, to make the channel self-synchronizing. The USENIX abstract
  highlights that the primitive needs no architectural high-resolution timer.
  [USENIX page](https://www.usenix.org/conference/usenixsecurity23/presentation/zhang-ruiyi)
- Guo et al., *Robust and self-synchronous network covert timing communication
  model based on spread Manchester code* (Journal of Southeast University (Natural
  Science Edition), 2015), uses spread-Manchester-coded time-slot pairs so the
  modulated stream is self-synchronizing; the abstract frames this as a response
  to fragile synchronization in IPD channels.
  [Abstract](https://opaj.napstic.cn/periodicalArticle/0120150500046811)
- Wireless/covert-frame papers may use a physical preamble/SFD field for
  synchronization, e.g. Seong et al., *Practical Covert Wireless Unidirectional
  Communication in IEEE 802.11 Environment* (IEEE IoT Journal 2023), which uses
  a synchronization/preamble field and SFD in its covert frame.
  [Paper](https://ieeexplore.ieee.org/document/9881568)

Self-synchronizing codes are attractive when no timer exists, but they are not
free: they add transitions/codewords and reduce the effective symbol rate, and
they may interact badly with a slow counter like `TCC_BUSY`.

### 1.5 Oversampling and phase search

A receiver that is not handed the exact symbol phase can sample faster than the
symbol rate and search for the correct phase or use a sliding window. This is a
standard physical-layer/clock-recovery idea and appears in microarchitectural
timing channels when the sender/receiver clocks are only approximately aligned.
It is different from a transmitted preamble: the receiver spends local
computation, not channel slots, to find the boundary. Clock-skew-tolerant
channels use a related idea, sometimes adjusting the interval by an observed
offset [Block and Noubir 2015](https://dl.acm.org/doi/abs/10.1145/2808425.2808433).

Our current harness does not do this: it treats any run whose expected start
drifts beyond the gate as invalid. A real receiver could search an offset around
the expected start, at the cost of receiver computation and a larger ambiguity
set, instead of spending payload slots on a synchronization preamble.

### 1.6 One-time training vs per-frame pilot

Paper-level "synchronization assumed" does not automatically imply "the
address-to-returned-slot mapping is known." In microarchitectural work the
resource mapping is usually fixed/known or characterized once. In a dynamic
allocation setting such as ours, mapping and threshold are **channel state
estimation**. A sound division is:

- slot timing: assumed synchronized (shared clock) or recovered by a start
  trigger/phase search;
- mapping and threshold: one-time calibration at the beginning of a session or
  allocation, then a long payload stream;
- re-calibration only when the allocation or mapping changes.

Profiling/calibration is normally reported as setup overhead, not called
synchronization. It is not automatically free: if the allocation changes every
run, one-time-per-run calibration is still a real per-run cost. The fix is a
persistent victim allocation or longer payload per calibration, not hiding the
cost under "synchronization assumed."

## 2. What security papers typically assume (and what they do not)

1. **Same-host microarchitectural channels: shared clock is the norm.** The
   papers cited above state timestamp-counter or shared-time-slice assumptions
   and spend no preamble slots per payload symbol.
2. **Network timing channels: separate clock transport.** They use NTP/PTP,
   provide a start-of-frame mechanism, and sometimes characterize clock skew or
   allow periodic resynchronization.
3. **Robust channels: count synchronization overhead.** Cloud-cache and
   self-synchronizing work explicitly treats insertions/deletions as channel
   errors and uses framing/feedback or Manchester coding. These designs report
   their overhead or rate penalty.
4. **Different threat models permit different assumptions.** Same-UID/same-host
   processes can plausibly share a monotonic clock; cross-VM/cloud or remote
   network channels cannot always rely on a usable high-resolution shared clock,
   which is why the robust cache and NTP designs differ.
5. **"Synchronized" usually means slot/frame timing, not known microarchitectural
   mapping.** Mapping/threshold calibration remains a separate experimental
   control and should be described separately.

## 3. Application to the MI210 TCC_BUSY channel

### What is established by the data

- 32-lane/10 ms coded validation: mapping confident 4/4, strict bit BER
  0.0078125, goodput 3078.79 bit/s with the 32 calibration slots counted;
- 20 ms complete points: 1, 2, 8, 32 lanes;
- 4-lane coded: payload-label oracle shows wrong positions in r02/r03/r04, and
  r01 has correct positions but high BER even with mean and median thresholds;
- 16-lane coded: target runs fail because the victim reports slot lateness
  (`victim_exit=9`), not because payload BER is high;
- 1-lane coded attempt 4 succeeds after earlier `max_begin_drift` errors.

Thus the 4-lane and threshold failures are not synchronization. The 1-lane and
16-lane failures are host-level timing and a strict experiment gate, not a
failure of the shared slot clock inside the victim.

### Proposed paper-level model

For a same-host threat model:

- Assume a shared `CLOCK_MONOTONIC` clock and an agreed future start time (or a
  one-time start barrier/event); slot boundaries are known.
- Do not put a per-frame synchronization preamble in the payload rate.
- Measure payload BER/goodput with the real per-allocation calibration overhead
  reported separately; do not silently remove it if calibration is per run.
- Prefer one-time calibration per allocation plus a long payload stream. If the
  allocation changes each run, either hold a persistent allocation for the
  session or accept and report per-run calibration cost.
- For experiment reliability, replace the strict `max_begin_drift` all-or-nothing
  gate with a receiver-side phase search/start-offset estimate, or use a start
  event and shorter sessions. A timing-invalid run is an experiment failure, not
  channel BER.

### What we should not claim

- Do not call the 528-slot one-hot pilot "synchronization overhead"; it is
  calibration. Calling it sync confuses two mechanisms.
- Do not claim that a paper assumes the mapping is known just because it assumes
  clock synchronization. Our mapping changes with allocation; that is a distinct
  calibration problem.
- Do not use self-synchronizing Manchester as a free fix. It may solve clock
  recovery without a timer, but at a symbol-rate and counter-response cost that
  has not been tested here.

## 4. Suggested next design before returning to experiments

1. **Write the protocol model down first**: shared monotonic clock + start
   barrier/phase search; calibration separately.
2. **Persistent allocation or session**: one calibration, then many payload
   slots. This makes calibration overhead genuinely small without deleting it
   from accounting.
3. **4-lane calibration**: use short one-hot as the known-good fallback, or
   redesign mapping identification; do not keep treating the coded score as
   reliable without a payload-oracle check.
4. **16/32-lane timing**: shorten payload or use a receiver phase search; keep
   the timing gate visible.
5. **Paper metrics**: report payload-only capacity under the synchronized
   assumption, plus calibration slots and steady-state calibrated rate separately.

## References

1. K. Xu, M. Tang, Q. Wang, H. Wang. *New Covert and Side Channels Based on Retirement.* arXiv:2307.12486, 2023. https://arxiv.org/abs/2307.12486
2. S. Gast, J. Juffinger, L. Maar, C. Royer, A. Kogler, D. Gruss. *Remote Scheduler Contention Attacks (Extended Version).* arXiv:2404.07042, 2024; FC 2024. https://arxiv.org/abs/2404.07042
3. R. Krösche, K. Thimmaraju, L. Schiff, S. Schmid. *I DPID It My Way! A Covert Timing Channel in Software-Defined Networks.* IFIP Networking 2018. https://ar5iv.labs.arxiv.org/html/2403.01878
4. C. Maurice, M. Weber, M. Schwarz, L. Giner, D. Gruss, C. A. Boano, S. Mangard, K. Römer. *Hello from the Other Side: SSH over Robust Cache Covert Channels in the Cloud.* NDSS 2017. https://www.ndss-symposium.org/ndss2017/ndss-2017-programme/hello-other-side-ssh-over-robust-cache-covert-channels-cloud/
5. R. Zhang, T. Kim, D. Weber, M. Schwarz. *(M)WAIT for It: Bridging the Gap between Microarchitectural and Architectural Side Channels.* USENIX Security 2023. https://www.usenix.org/conference/usenixsecurity23/presentation/zhang-ruiyi
6. X. Guo, G. Cheng, A. Zhou, W. Pan, C. Zhu. *Robust and self-synchronous network covert timing communication model based on spread Manchester code.* Journal of Southeast University (Natural Science Edition), 45(1), 2015. https://opaj.napstic.cn/periodicalArticle/0120150500046811
7. K. Block, G. Noubir. *Return of the Covert Channel, Data Center Style.* CCSW 2015. https://dl.acm.org/doi/abs/10.1145/2808425.2808433
8. S. Cabuk, C. E. Brodley, C. Shields. *IP Covert Timing Channels: Design and Detection.* ACM CCS 2004. https://dl.acm.org/doi/10.1145/1030083.1030108
9. H. Seong, I. Kim, Y. Jeon, M.-K. Oh, S. Lee, D. Choi. *Practical Covert Wireless Unidirectional Communication in IEEE 802.11 Environment.* IEEE Internet of Things Journal 10(2), 2023. https://ieeexplore.ieee.org/document/9881568
