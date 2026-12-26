# Basalt2Flow UX and deployment diagnosis

Date 2026-12-26. This report records the four-track continuation after Step 0.
All changes remain local and no repository was pushed.

## Safety boundary

Skydive was running on the Windows workstation throughout this round. Local work
used headless CPU tests, mock input sinks, offline audio fixtures, and localhost
loopback only. No OS input injection, cursor movement, clipboard mutation,
foreground-window call, visible GUI, microphone capture, global hook, or local
GPU workload was used.

## Step 0 closure

The required earlier changes were committed locally before the swarm started.

| Repository | Commit |
|---|---|
| `E:\basalt` | `5fa3793` |
| `E:\EagleHound` | `87a8ce1` |
| `E:\FlowTrainer` | `cfafe4c` |
| `E:\FlowDataKit` | `6490277` |

No push was performed.

## Track 1 findings in Basalt

The dual-card 45/45 collapse was traced to the producer path. A2 and B236 used a
single latest-wins pending vision slot. During a burst, a new `VISION_PUSH`
overwrote the older pending frame before the asynchronous consumer encoded it.
The previous trace had 43 submitted frames, 28 completed frames, and 15 frames
never encoded. Encoded packet sequence and PTS remained paired, and history depth
was one, which rules out a primary PTS, M-RoPE, or history-position race.

The fix is a bounded FIFO `VisionPendingQueue` with explicit oldest-frame
shedding on overrun. The FLOWB002 format-45 bridge is diagnostic-only and remains
disabled unless `BASALT_FLOW_PACKET_INPUT=1` is set. The queue regression covers a
43-frame burst and the 65-frame overrun case. The remote host build completed
676/676 targets. Focused tests passed 3/3, flow-selection tests passed, and the
flag table passed 43/43 cases.

A host-side `AheadCompactor` state machine now starts shadow snapshots at a
configurable KV watermark, advances in bounded slices, supports cancellation, and
commits only after the consumer catches up. The existing synchronous
`SESS_COMPACT` path remains compatible. This round did not prove a full backend
KV-page copy or a real `<5 ms` atomic slot switch, and no latency P95 or maximum
claim is made without the unavailable deployment model.

The remote Linux suite produced 2,528 passing tests, 19 skipped tests, and 5,505
passing subtests. Two heartbeat-rate timing cases failed by small threshold
margins. They are unrelated timing-baseline failures in `SparseLines` and
`TerminalRates`, not regressions attributable to the changed serving code.

## Track 2 interaction layer

The client now accepts compact RIL actions in shadow mode and through the WS
adapter. Supported forms include click, right-click, scroll, key, type, and wait.
JSON actions remain compatible. `text_delta` parsing dispatches type fragments as
they arrive and emits no duplicate final type event. Observations include
`elapsed_ms_since_last_action` and the previous action summary, with profile
instructions to wait for a new frame before repeating an action.

The local suite passed 149 tests, with 6 skipped and 17 deselected. The RIL parser
microbenchmark used two deltas over 2,000 parser-only iterations. Median parsing
was 0.0006 ms and P95 was 0.0007 ms. All input sinks were mocks and no desktop
side effect was enabled. The native directory was cleaned and rebuilt headlessly
with `native/build.cmd`, producing 17/17 successful targets.

## Track 3 voice commander

The new voice module provides an offline WAV/PCM adapter, mock push-to-talk state
machine, short-noise rejection, and a localhost TCP JSON-line receiver. A voice
message is translated into the existing interrupt, user, and step flow. The
optional sherpa-onnx SenseVoice or Paraformer runner is gated behind
`EAGLEHOUND_VOICE_ALLOW_LIVE=1` and is documented as a user-started manual mode.

The voice tests passed 3/3 and the native receiver wiring was covered by the
17/17 native build. The local environment does not have `sherpa_onnx` or a ready
Chinese model, so a real microphone ASR end-to-end latency was not measured and
is not claimed. Automated tests used fixtures and loopback only. This confirms
zero focus stealing and zero Skydive interference for the tested path.

## Track 4 NVFP4 diagnosis

`FlowTrainer/scripts/route34_diag.py` and its two host tests validate the exact
FLOWB002 feature fixture shape, BF16 tail, and named report deltas. They passed
2/2 with CUDA disabled.

The requested 480-question NVFP4 versus W8A16 isolation could not be run
responsibly. The prior sealed NVFP4 model handle is gone, and the remote host has
no reusable 35B `.basalt` or equivalent model pack. The remaining `long.basalt`
is not the requested deployment. Repacking original weights or substituting a
different engine would invalidate the experiment, so no NVFP4 scores, scaling
attribution, or `run34b` release statement is fabricated. The single-ViT
latency ablation is likewise pending the same deployment fixture.

## GPU accounting

The lab dashboard API and `nvidia-smi` cross-check found idle candidates GPU 0
(`GPU-d4f94119-747f-d5f0-7671-2a8089ee5fa7`) and GPU 6
(`GPU-1ba5825e-38ee-5dc3-2514-eb000355f95b`). No GPU experiment was started in
this round because the required model pack was unavailable. Therefore there is
no claimed training or deployment occupancy, and no fabricated release/return
measurement. The cards remained available after the checks.

## Acknowledgement

The compact interaction design takes engineering inspiration from FlashCUA
(CMU L3, 2026, Apache 2.0). The implementation here is independent and keeps the
existing EagleHound shadow-mode and safety contracts.


## Swarm continuation on 2026-12-26

### Track A

The two new host tests for the bounded vision FIFO and the AheadCompactor passed
2/2 on the remote Linux build. The NVFP4 package was found at
`/root/models/Qwen4-35B-A3B-Basalt/Qwen4-35B-A3B-NVFP4.basalt`, with size
34,384,266,513 bytes and the previously recorded SHA256 prefix
`09bc931b1a7b`. The real backend compactor is still incomplete. The current
AheadCompactor schedules CPU shadow work and calls `observe()+tick()` once per
generation. It does not yet allocate backend KV context slots, copy KV pages, run
a background worker, or atomically switch a live model slot. No real compaction
latency or OOM claim is made.

### Track B

The remote route34 diagnostic environment already contains the NVFP4 model, the
FLOWB002 format-45 packet path, and the `run34a` and isolated `run34b` fixtures.
The existing true-model `run34b` evaluation completed 480 questions without OOM
using the 236 by 2048 BF16 packet path. Its selected report records step 240 as
eligible, with motion 39/40, turn 20/20, mining 31/32, and GUI 18/60. A fresh
480-question pure-quantization versus scaling split was not rerun because the
repository has no packet-injection driver that pins the exact 236-row BF16 fixture
into the true Basalt serving process. The existing evidence is retained as a
diagnostic and does not promote run34b. A single-ViT reuse measurement is also
pending that driver.

### Track C

Installed `sherpa-onnx==2.0.4` into the local `.venv` and unpacked the official
SenseVoice-small INT8 package under `models/asr/`. The bundled Chinese WAV decoded
as `开饭时间早上九点至下午五点`. Ten CPU decodes measured a warm P95 near 127 ms
with a cold-start maximum near 1.37 s. The loopback sender delivered a JSON voice
message to a localhost test receiver in 4.82 ms. No microphone, global hook,
clipboard, focus change, or desktop input was used. The repository's three short
voice fixtures remain synthetic protocol fixtures and were not misreported as
Chinese speech accuracy evidence.

The final lab dashboard snapshot showed GPUs 1, 2, 3, 4, 6, and 7 at 504 MiB,
zero utilization, and no processes. The accompanying `nvidia-smi` query reported
1148 MiB and 100 percent on those same baseline cards. Both readings are
preserved in `.agent-workbench/verification/lab09_gpu_return_20261226.json` and
the discrepancy remains unresolved.
