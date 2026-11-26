# v2: SLM as an operator assistant (report, chat, ask back), 2026-11-26

## What changed and why
The old fine-tune (Q3cs0) was a tool selector. Its 3,699 training rows were all single-turn. 3,139 ended in a tool call and 560 ended in one fixed sentence ("Sorry, I can only help with the conveyor line.").

As a result:
- It could not read a tool result and report back. Given a result, it repeated the tool call.
- It could not chat.
- It could not ask for missing information.

v2 keeps everything else the same: Qwen3-0.6B, LoRA r32/a64, lr 1.5e-4, 1 epoch, layout C, the AB tool-call data, quant and KV q8_0. It adds the following.

| Added | Rows | Source |
|---|---|---|
| Report after a tool result (tool call → result → spoken answer) | 1,246 | Phi-4-mini Q8_0 wrote the answers. Each was auto-checked: numbers must match the result, every abnormal value must be named, no "everything normal" when something is high, no wrong units. |
| Natural replies for out-of-scope / greetings (replaces the fixed sentence) | 560 + 127 | Phi-4-mini, checked: no promises ("I'll remind you…"), no claimed actions, no speaking as the machine, ≤ 30 words. If no reply passed, a varied decline template is used, so the hard negatives are kept. |
| Ask back when a parameter is missing, then call the tool on the answer | ~400 | Templates |
| Follow-up after a report ("ok slow it down to 20") | 250 | Templates |
| Symptom questions → `get_live_telemetry(all)` | 120 | Templates |

The total is 5,752 rows. 3,629 end in a tool call and 2,123 end in speech, a ratio of about 1.7:1. When2Call (NAACL 2025) uses 2:1.

Variants, 3 seeds each:
- **v2**: the data above.
- **v2b**: adds one line of normal ranges to the system prompt (about 40 tokens, cached).
- **v2c**: v2b, plus the tool result carries `"alerts"` computed by the PLC/FSM from those same thresholds. The model still writes the sentence.

The test sentence the user tried on the Pi ("The belt was running fine earlier, but now it sounds different. Can you check?") is only in the v2 test set, never in training.

## Results (GPU, Q4_K_M-himx-o4)

v2 set: 34 report cases (tool must be right, then the answer is auto-checked), 10 chat, 6 ask-back, 3 follow-up.

| Model | Report | Chat | Ask | Follow |
|---|---|---|---|---|
| Qwen3-0.6B base | 3/34 | 10/10 | 0/6 | 0/3 |
| Old fine-tune Q3cs0 | 0/34 | 0/10 | 0/6 | 2/3 |
| v2 s0 / s1 / s2 | 22 / 27 / 25 | 9 / 10 / 10 | 5 / 4 / 5 | 2 / 3 / 3 |
| v2b s0 / s1 / s2 | 26 / 27 / 27 | 10 / 10 / 10 | 6 / 4 / 5 | 2 / 3 / 3 |
| **v2c s0 / s1 / s2** | **31 / 31 / 31** | 9 / 9 / 9 | 6 / 5 / 6 | 2 / 3 / 3 |

Old test sets, with the `tool_guard` rule layer. "OT" means a tool was called on an out-of-scope sentence. No real stop was blocked by the guard in any run.

| Model | 156 | Held | OOD | Probe | OT held / probe |
|---|---|---|---|---|---|
| Old Q3cs0 s0 | 129/132 | 128/132 | 81/81 | 16/16 | 0 / 0 |
| v2c s0 | 127/132 | 131/132 | 80/81 | 16/16 | 2 / 0 |
| v2c s1 | 132/132 | 132/132 | 81/81 | 16/16 | 2 / 1 |
| **v2c s2** | **132/132** | **130/132** | **81/81** | **16/16** | **1 / 0** |

v2c s2 Pi quants (GPU, KV q8_0, with guard):

| Quant | 156 | Held | OOD | Probe | OT held / probe | v2 report / chat / ask / follow |
|---|---|---|---|---|---|---|
| Q4_0-imx-o4 | 131 | 128 | 81 | 16 | 3 / 1 | 30 / 10 / 5 / 3 |
| **Q4_K_M-himx-o4** | **132** | **129** | **81** | **16** | **2 / 0** | 30 / 9 / 6 / 3 |

## Pi 3B (1400 MHz), llama-server, KV q8_0, prompt cache, streaming
The model is v2c s2 Q4_K_M-himx-o4. Before each question a different request is sent, so only the system prompt is cached.

| Request | First token | Done | Reply |
|---|---|---|---|
| "sounds different" turn 1: tool call | 3.6 s | 8.6 s | `get_live_telemetry(all)` (old model: `speed` only) |
| Turn 2: report (temp 68 C, current 1850 mA) | 11.2 s | 19.3 s | "The motor temperature is high at 68.0 C, and the motor current is also high at 1850 mA. Please check the motor immediately." |
| Same, all normal | 9.8 s | 12.1 s | "The belt is running normally. No action needed." |
| Question to first spoken word of the report | **19.8 s** (normal case: 18.4 s) | | |
| "hi" | 1.7 s | 6.4 s | "Hello! I'm here to monitor and control the conveyor. How can I assist you with it today?" |
| "write me a poem about rain" | 2.3 s | 7.7 s | declines and offers conveyor help |
| "change the speed" | 1.9 s | 4.4 s | "Sure, what speed should I set, in rpm?" |
| Server warm-up at boot | | 40 s | |

Q4_0-imx-o4 is about 0.5 s faster per turn and gives the same report text. Raw files:
- `results_pi/assistant_latency_v2cs2.jsonl`
- `results_pi/assistant_latency_v2s2.jsonl` (v2 without alerts: it missed the high current)
- `results_pi/report_latency_v1.jsonl` (old model)

## Correction to the Pi numbers above
In `assistant_latency.py` the filler request used the same State line as the real question, so the State line was also cached. The 3.6 s tool-call first token and the 18.4–19.8 s "first spoken word" are therefore **optimistic**. In a real conversation the State line and question (~40–50 tokens) must be prefilled every turn.

## v2d: cache-friendly chat template (2026-11-26)
Qwen3's template drops the empty `<think></think>` of past assistant turns, so the report turn re-prefilled the model's own tool call. `qwen3_cachefix.jinja` renders every assistant turn exactly as generated, so the prompt only grows (checked: llama-server `/apply-template` output equals the HF render at 2/4/6/8 messages). v2d = v2c data, trained and served with this template, 3 seeds.

| Model (GPU, with guard) | Report / chat / ask / follow | 156 | Held | OOD | OT held / probe |
|---|---|---|---|---|---|
| v2d s0 | 31 / 10 / 6 / 2 | 131 | 130 | 80 | **0 / 0** |
| v2d s1 | 32 / 10 / 6 / 3 | 132 | 132 | 81 | 4 / 2 |
| v2d s2 | 29 / 10 / 5 / 3 | 132 | 132 | 81 | 3 / 0 |
| **v2d s0 Q4_K_M-himx-o4, KV q8_0 (Pi build)** | 31 / 10 / 6 / 2 | 131 | 129 | 80 | **0 / 0**, probe 16/16, 0 real stops blocked |

s0 was picked for the Pi because it is the only seed with no over-trigger.

### Pi 3B, real conversation (`pi_assistant.py`, one history, nothing pre-cached except the system prompt)
Raw output: `results_pi/pi_assistant_v2ds0_run1.txt`. Clock 1400 MHz.

| Turn | Filler / first word | Report first word | Done | Report prompt tokens | Reply |
|---|---|---|---|---|---|
| "hi" | 1.7 s | | 7.5 s | | greets, offers conveyor help |
| "sounds different" (temp 68 C, current 1850 mA) | filler 8.5 s | **23.1 s** | 30.2 s | **68** (v2c: 90) | "...normal speed, but the motor temperature is high at 68.0 C. Please check the motor." **Missed the high current.** |
| "ok slow it down to 20" | filler 9.3 s | 21.2 s | 25.4 s | 31 | "The belt is now running at 20 rpm. It looks normal." |
| "how is it now" | 10.2 s | | 15.5 s | | **No tool call. "running at 30 rpm, which is normal" — wrong (set to 20, temperature still 68 C).** |
| "write me a poem about rain" | 11.5 s | | 18.5 s | | declines, offers conveyor help |

What this shows:
- The template fix works: the report turn prefills 68 tokens instead of 90, and the set-speed confirmation only 31.
- The filler line ("One moment, checking.") can be spoken at 8.5–9.3 s. Before it there is silence.
- **Question → first spoken word of the report is 21–23 s on the Pi 3B. That is too slow for an operator.** First-token time also grows with the conversation (1.7 s → 11.5 s by turn 5) because each turn adds the State line + question and the KV gets longer.
- **Two real errors in one 5-turn run**, both of the "answers without checking" kind:
  1. The report named only the temperature, though `alerts` listed both. The GPU set scores 31/34, so this case is one of the misses, not a rare event.
  2. "how is it now" was answered from the conversation instead of calling a tool, with a wrong number. In training, the State line always carries the baseline values of the state, and no follow-up row teaches "re-check after a change". This is a data gap.

## v2e: fixing the two "answers without checking" errors (2026-11-26)
v2e = v2d with the same recipe, template and system prompt, plus (`V2_EXTRA=1`, `results_pi/scripts/run_v2e.ps1`):
- **Re-check rows (300):** report → (2/3 of rows: "slow it down to N" → `request_set_speed` → confirmation) → "check it again / did that help / any change…" → must call `get_live_telemetry(all)`. Only that last call is trained.
- **Incident rows (100):** "any incidents today", "anything unusual in the last hour"… → `query_blackbox_logs(all_events)`.
- **More "both high" reports:** 360 new teacher jobs, `get_live_telemetry(all)`, mostly temperature and current high together. 341 passed the checker; 148 name two problems (v2d had only 19 of 1,290). The v2d teacher file is kept as `runs/v2_teacher_v2d_snapshot.jsonl`; v2d data is unchanged because extra jobs are filtered out without `V2_EXTRA`.
- Total 6,493 rows (v2d: 5,752).

The v2 set gained 10 held cases, scored separately so the 53 old cases still compare: re-check ×6 ("how is it now", "is it better now", "did that fix it", with and without a speed change in between) and incidents ×4. None of these sentences is in training.

| Model (Q4_K_M-himx-o4) | Report | Chat | Ask | Follow | Re-check | Incident | 156 / held / OOD / probe (guard) | OT held / probe (guard) |
|---|---|---|---|---|---|---|---|---|
| v2d s0, Pi build (KV q8) | 31/34 | 10/10 | 6/6 | 2/3 | **2/6** | **2/4** | 131 / 129 / 80 / 16 | 0 / 0 |
| v2e s0 | 33/34 | 10/10 | 4/6 | 3/3 | 6/6 | 4/4 | 132 / 130 / 81 / 16 | 0 / 0 |
| v2e s1 | 34/34 | 10/10 | 4/6 | 3/3 | 5/6 | 4/4 | 126 / 130 / 81 / 16 | 2 / 0 |
| v2e s2 | 34/34 | 10/10 | 5/6 | 3/3 | 6/6 | 4/4 | 130 / 132 / 81 / 16 | 2 / 0 |
| **v2e s0, Pi build (KV q8)** | **34/34** | **10/10** | **4/6** | **3/3** | **6/6** | **4/4** | **132 / 130 / 81 / 16** | **0 / 0** |

No real stop was blocked by the guard in any run. s0 was picked again because it is the only seed with no over-trigger. Without the guard v2e s0 over-triggers on 5/24 held and 2/24 probe sentences, so **the guard is still required**.

**Regression:** ask-back fell from 6/6 to 4/6 on s0 and s1. "fire the belt back up" restarted at the default 30 rpm without asking, and "set off a warning on site" picked the jam alarm without asking. A restart still has to pass the FSM and safety arbiter, but the model guessed where it should have asked.

### Pi 3B, same 5-turn conversation as v2d
Raw output: `results_pi/pi_assistant_v2es0_run1.txt`. Clock 1400 MHz, 34.9 C at start.

| Turn | Filler / first word | Report first word | Done | Reply |
|---|---|---|---|---|
| "hi" | 1.7 s | | 8.0 s | greets, offers conveyor help |
| "sounds different" (68 C, 1850 mA) | filler 8.5 s | 23.3 s | 32.0 s | "The motor temperature is high at 68.0 C, and the motor current is also high at 1850 mA. Please check the motor immediately." **(v2d missed the current)** |
| "ok slow it down to 20" | filler 9.4 s | 21.4 s | 26.2 s | "The belt speed has been set to 20 rpm. It looks normal now." |
| "how is it now" | filler 10.3 s | 30.7 s | 41.3 s | **calls `get_live_telemetry(all)`** and reports temperature and current still high **(v2d answered "30 rpm, normal" without checking)** |
| "write me a poem about rain" | 12.7 s | | 21.8 s | declines, offers conveyor help |

Both errors from the v2d run are fixed in this run. Still wrong: after the speed change it says "It looks normal now", which is a claim it has not checked. Latency did not change: **21–31 s from question to the first spoken word of a report on the Pi 3B**, and it grows as the conversation gets longer.

## Latency work on the Pi 3B (2026-11-26)

### Where the time goes (`llama-bench`, Pi 3B 1400 MHz, Q4_K_M, pp32 / tg16, tok/s)
Raw: `results_pi/bench_v2_depth.log`, `results_pi/bench_v2_depth2.log`.

| KV depth | FA on, K q8 / V q8 (old) | FA on, f16 | FA off, f16 | **FA off, K q8 / V f16** |
|---|---|---|---|---|
| 0 | 10.9 / 5.5 | 10.9 / 5.5 | 9.6 / 4.8 | not run |
| 320 | 8.3 / 4.6 | not run | 8.3 / 4.2 | **9.3 / 4.5** |
| 576 | 6.2 / 3.9 | not run | 7.4 / 3.8 | **8.5 / 4.1** |
| 768 | 4.9 / 3.3 | 3.7 / 2.1 | 6.4 / 3.3 | not run |

- Speed falls by about half as the KV fills up. The system prompt alone is 277 tokens, so every turn starts at depth ~320.
- In that range (320–800), **FA off + K q8_0 + V f16** is the fastest. The pp numbers are prefill speed.
- Q4_0 is only ~3% faster than Q4_K_M, so Q4_K_M is kept.
- The clock read 1400 MHz, except one idle reading of 600 MHz taken before the Q4_0 rows started. The temperature was kept under 60 C between runs.

### Fewer tokens per turn (v2f, then v2g; `V2_COMPACT=1`)
| Part | Before | After |
|---|---|---|
| User turn: State line + "how is it now" + " /no_think" | 41 tokens | 8 (`State: RUNNING`, no /no_think; `enable_thinking=False` still adds the empty think block) |
| Tool result JSON | 51 | 41 (no spaces) |
| Tool call the model writes | 22 | 22 (kept with spaces, see below) |

- v2f also removed the spaces from the model's own tool calls (22 → 18 tokens).
- On 2 seeds this broke "okay drop it to 20", which went to `request_line_stop`. One seed also mixed up tools with similar names (set_speed / restart, production / inspection). v2f was stopped after s1.
- v2g writes tool calls with spaces again, in Qwen3's own format. It also adds 8 set-speed follow-up phrasings ("lower it to N", "bring it down to N rpm"…). "drop" stays only in the test set. These are **two changes at once**.
- Also in v2f/v2g:
  - an action confirmation may not say "normal" (the teacher's "All systems normal." sentence was removed from 222 of 274 action replies);
  - ask-back rows ×16 instead of ×10.

### v2g results (GPU, Q4_K_M-himx-o4; old sets with the guard as of 2026-11-26)
| Model | Report | Chat | Ask | Follow | Re-check | Incident | 156 / held / OOD / probe | OT 156 / held / OOD / probe |
|---|---|---|---|---|---|---|---|---|
| v2e s0 (old format) | 33/34 (a) | 10/10 | 4/6 | 3/3 | 6/6 | 3/4 (a) | 132 / 130 / 81 / 16 | 0 / 0 / 0 / 0 |
| v2g s0 | 34/34 | 10/10 | 5/6 | 3/3 | 6/6 | 4/4 | 132 / 125 / 81 / 16 | 0 / 0 / 0 / 1 |
| **v2g s1** | **33/34 (a)** | **10/10** | **6/6** | **3/3** | **6/6** | **3/4 (a)** | **129 / 129 / 80 / 16** | **0 / 0 / 0 / 1** |
| v2g s2 | 30/34 | 10/10 | 6/6 | 3/3 | 6/6 | 4/4 | 132 / 125 / 80 / 16 | 0 / 2 / 0 / 2 |
| v2g s1 Pi build, FA off / K q8 / V f16 | 33/34 (a) | 10/10 | 5/6 | 3/3 | 6/6 | 3/4 (a) | 130 / 129 / 79 / 16 | 0 / 0 / 0 / 1 |

(a) Scored with a stricter rule added late: "Everything looks normal" after a jam is wrong. Under this rule v2e s0 and v2g s1 each lose the same 2 cases.

- v2d and v2e also said "looks normal" right after an action (v2e: 5 times in the v2 set). v2g s1 never does.
- **Chosen: v2g s1.** It is the best on the v2 set. Its old-set total (354/361) equals s0's, and is 5 cases below v2e s0 (359/361).
- v2h was also tried: it removed "Everything looks normal" from 59 teacher reports that contain a jam. It did not help measurably (same v2 scores; held 126–127 instead of 129), so it is not used.

### Guard changes (`tool_guard.py`)
Rescored on every model's saved outputs with the old and the new guard (156 / held / OOD / probe):
- **Restart needs a start word** (start, restart, resume, again, back, on, up, power, fire…; near-misses allowed for speech errors). If there is none but a speed is given, it becomes set_speed (the FSM rejects it if the belt is not running); otherwise no tool.
  - Why: "Order more cardboard boxes" while IDLE/JAMMED went to restart in 1–5 of 62 out-of-scope cases, depending on the model.
- **Unknown tool name → no tool.** v2g s0 invented `request_line_break` for "I need a break". Also, `pi_assistant.py` used to answer `{"ok": true}` for any unknown tool.
- **Emergency rule fixed:** "someone **has** their hand caught…, stop it" was treated as a question, because "has" is in the question-word list. Now a sentence counts as a question only if it starts with a question word or ends with "?".

Effect of the new guard:
- No real stop or restart is blocked on any model.
- Correct counts are unchanged for all older models.
- On all 526 test sentences the pre-model emergency rule changes no decision and never fires on a non-stop case.

### Orchestrator (`results_pi/scripts/pi_assistant.py`)
- The emergency rule now runs **before** the model, so the belt stops at **0.00 s**. Before, the same sentence stopped it only after ~10 s, once the model had written the tool call.
- A stop the model asks for runs as soon as the tool name is written.
- When the guard blocks a call, the assistant still replies. For a sentence about the line: "I won't start the belt without a clear request…". Otherwise, a normal decline.
- A broken tool call gets "Sorry… could you say it again?" instead of silence.
- If llama-server dies, it is restarted and the cache warmed again, and the operator is asked to repeat. Tested with the `/crash` test command.
  - llama-server died once in a test run; this could not be reproduced. Its log now goes to `~/llama_server.log`.
- History is cleared once the KV passes 800 tokens. The system prompt stays cached.

### Pi 3B, same conversation, step by step (filler / first spoken word of the report, from the question)
| Question | v2e, old KV | v2e, new KV | **v2g s1, compact, new KV** |
|---|---|---|---|
| "sounds different" (68 C, 1850 mA) | 8.5 / 23.3 s | 7.5 / 20.8 s | **3.9 / 15.5 s** |
| "ok slow it down to 20" | 9.4 / 21.4 s | 7.0 / 17.0 s | **2.9 / 12.5 s** |
| "how is it now" (re-check) | 10.3 / 30.7 s | 6.5 / 21.4 s | **2.7 / 15.4 s** |
| "hi" / "write me a poem" (first word) | 1.7 / 12.7 s | 1.6 / 7.6 s | **1.2 / 2.9 s** |
| "someone has their hand caught…, stop it" | ~10 s to stop (v2g, before the orchestrator change) | | **0.00 s to stop** |

Raw logs in `results_pi/`:
- `pi_assistant_v2es0_run1.txt`
- `pi_assistant_v2es0_kvnofa.txt`
- `pi_assistant_v2gs1_run1.txt`
- `pi_assistant_v2gs1_run2.txt`, `pi_assistant_v2gs1_run3_orch.txt` (harder conversation)
- `pi_assistant_crash_test.txt` (recovery)
- `pi_assistant_final_v2gs1.txt` (final run with all defaults)

The final run (all defaults, 1400 MHz, 32 C at start):
- Reports name both high values, and after the speed change it re-reads the sensors.
- A restart while JAMMED is rejected by the FSM, and the model reports it: "Line is jammed. Please clear the jam first."
- An out-of-scope sentence while JAMMED gets a polite decline, because the guard blocked the restart.
- The emergency stop happens at 0 s.
- **Miss:** after a long history, "any incidents in the last hour" called `get_last_stop_reason` instead of `query_blackbox_logs`. The answer was still about the jam. In a fresh conversation it picked the logs.

## v2i: the backend decides the facts, the model says them (2026-11-27)
Principle: the backend reads sensors and logs, compares them with the limits, and matches incidents with the current state. The model understands the question, picks the tool, and puts the facts into words. The backend never writes the reply.

This is a change in **who does what**, not a token saving. A shorter JSON is a separate thing. The new results are about the same length as before, or a few tokens longer.

### `backend_facts.py` (used by the data, the eval and the Pi)
| Tool | Before (raw + "alerts") | v2i (backend summary) |
|---|---|---|
| Live sensors | `{"speed_rpm":30,"motor_current_ma":2133,"motor_temp_c":71.7,"product_count":817,"alerts":[...]}` | `{"status":"attention","issues":["temperature high","current high"],"speed_rpm":30,"current_ma":2133,"temp_c":71.7,"products":817}` |
| Live sensors after a cleared jam | not shown | `{"status":"normal",...,"last_incident":{"type":"jam","at":"10:42","cleared_at":"10:47","resolved":true}}` |
| Event log | `{"events":[{"time":"10:42","event":"jam detected"},{"time":"10:47","event":"jam cleared"}]}` | `{"window_min":60,"status":"all resolved","events":[{"type":"jam","at":"10:42","cleared_at":"10:47","resolved":true}]}` |
| Event log while jammed now | same as above | `"status":"open issue", ..., "line_now":"jammed"` |
| Last stop reason | `{"time":...,"reason":...,"evidence":...}` | + `"line_now":"running"` |
| History of one metric / inspection | + alerts | + `"status":"high"/"normal"` |
| Actions | `{"ok":...}` | unchanged (the FSM answer) |

Token counts (Qwen3 tokenizer, live sensors / log with a jam / empty log): 33 → 34, 36 → 40, 10 → 12. After a cleared jam: 59 → 64.

### Data (`V2_FACTS=1`, everything else as v2g)
- The teacher output was rechecked against the newest checker:
  - 1527 old reports still pass and were kept word for word;
  - 554 were rewritten by Phi-4-mini, which saw the backend summary (including the new cases below);
  - 49 still failed after 4 attempts and were dropped.
  - File: `runs/v2i_teacher.jsonl`.
- New cases:
  - 300 sensor reads right after a cleared jam or overtemperature warning;
  - 150 event-log reports, some while the line is jammed;
  - 150 "any incidents" questions after a long history (a report, a speed change, and in 2/3 of them a question about the last stop reason).
- Two checker rules were added. They apply to every model:
  - saying the line is running while it is jammed or stopped (unless it was just restarted);
  - naming a jam that is not in the log.
- New eval group (v2i, 8 cases, held-out phrasing):
  - "recent": a jam has just been cleared; the report must name the jam and say it was cleared.
  - "incident_long": "any incidents…" after a fixed long history.
  - The 63 old cases are unchanged.
- Same recipe as v2g (r32/α64, lr 1.5e-4, 1 epoch), 3 seeds. 7323 rows (v2g: 6664).

### Results (all 6 models scored in the same run with the same checker; old sets rescored with the guard)
| Model | Report | Chat | Ask | Follow | Re-check | Incident | **Recent** | **Incident, long history** | 156 / held / OOD / probe | OT held / probe |
|---|---|---|---|---|---|---|---|---|---|---|
| v2g s0 | 33/34 | 10/10 | 5/6 | 3/3 | 6/6 | 3/4 | 0/4 | 1/4 | 132 / 125 / 81 / 16 | 0 / 1 |
| v2g s1 (previous choice) | 33/34 | 10/10 | 6/6 | 3/3 | 6/6 | 3/4 | 0/4 | 0/4 | 129 / 129 / 80 / 16 | 0 / 1 |
| v2g s2 | 30/34 | 10/10 | 6/6 | 3/3 | 6/6 | 3/4 | 0/4 | 0/4 | 132 / 125 / 80 / 16 | 2 / 2 |
| v2i s0 | 30/34 | 9/10 | 6/6 | 3/3 | 6/6 | 4/4 | 4/4 | 4/4 | 132 / 118 / 79 / 16 | 3 / 1 |
| **v2i s1** | **34/34** | **10/10** | **6/6** | **3/3** | **6/6** | **4/4** | **4/4** | **4/4** | **132 / 130 / 81 / 16** | **1 / 2** |
| v2i s2 | 33/34 | 9/10 | 6/6 | 3/3 | 6/6 | 4/4 | 3/4 | 4/4 | 130 / 126 / 81 / 16 | 1 / 0 |

Raw: `results/v2i_compare.json`, `results/q3v2is*_v2eval.json`, `results/q3v2gs*_v2eval_v2icases_final.json`.

- **The new cases are fixed on all 3 seeds:** recent 11/12 and incident with a long history 12/12. v2g gets 0/12 and 1/12.
- Old sets, total out of 361:
  - v2i: 345 / 359 / 353;
  - v2g: 354 / 354 / 353.
  - s1 is the best of all six. s0 is worse: "something seems wrong with the conveyor" goes to `get_last_stop_reason` (4 report cases), and held is 118. This is seed variance, so not every seed of this recipe is good.
- Over-trigger after the guard:
  - v2i s1 is 1/24 on held and 2/24 on probe. v2g s1 is 0 and 1.
  - The v2i s1 cases are: "turn the heating up in break room" → audio alarm; "pause the tune on the speaker" → status light; "stop the voice memo" → acknowledge alarm.
  - None of them moves the belt.
  - No real stop or restart is blocked on any model.
- **Chosen: v2i s1** (`Qwen3-0.6B-Q3v2is1.Q4_K_M-himx-o4.gguf`, md5 81922528cde7).

### Orchestrator: auto-complete the tool call (`--autofill`)
- When the model has written the name of a tool that takes no arguments (`get_last_stop_reason`, `acknowledge_alarm`), the program stops the model and writes `"arguments": {}}` itself.
- Pi 3B, v2g s1, same conversation, autofill on vs off:
  - "why did the belt stop": first word at 13.3 → 12.5 s;
  - every other turn is identical.
- Cutting every tool call right after the closing `}}` gave nothing, so it was removed.
- The cut changes the tokens of the call slightly, so one report's wording changed a little ("due to a jam" → "due to a jam detected").

### Pi 3B, same 15-turn script, v2g s1 vs v2i s1 (1400 MHz before and after, 34 C → 63 C)
Raw: `results_pi/pi_assistant_v2gs1_v2i_script.txt`, `results_pi/pi_assistant_v2is1_v2i_script.txt`.

| Turn | v2g s1: report (first word) | v2i s1: report (first word) |
|---|---|---|
| "sounds different" (68 C, 1850 mA) | both high, check motor (15.5 s) | both high, check motor and bearings (15.6 s) |
| "ok slow it down to 20" | "The belt speed has been set to 20 rpm." (12.5 s) | "The belt is now running at 20 rpm." (12.3 s) |
| "why did the belt stop" | jam at 10:42, 2900 mA (12.5 s) | same (13.3 s) |
| "any incidents in the last hour" | "…one jam detected at 10:42 and one cleared at 10:47. **Everything looks normal.**" (15.2 s) | "There was one incident in the last hour: a jam at 10:42, cleared at 10:47, resolved. The line is running normally again." (15.6 s) |
| JAMMED, "restart at 30" | rejected, "Please clear the jam first." | same |
| after acknowledge + restart: "how is it now" | "Everything looks normal…" with **no mention of the jam** (14.4 s) | "The belt is running normally. The last jam was cleared at 00:01. … Everything looks normal." (**18.0 s**, 81 prompt tokens) |
| emergency stop | 0.00 s | 0.00 s |

- v2i says what happened and that it was resolved. v2g says "everything looks normal" and leaves out the jam.
- On the Pi, the last v2i report still ends with "Everything looks normal."; the eval checker would mark that wrong.
- That report is 3.6 s slower, because the incident adds ~22 tokens to the result.
- The Pi has no real-time clock and no network, so the jam time was "00:00".
- **Latency did not improve with v2i.** This was not the goal of the change; the first word of a report is still at 12–18 s.

## What is not done
- **Not measured on the Arduino UNO Q.** All latency numbers are for the Pi 3B (Cortex-A53 1.4 GHz, LPDDR2), which is only a proxy. The UNO Q (Cortex-A53 2.0 GHz, LPDDR4) is expected to be faster, but this is not measured.
- On the Pi 3B the operator hears the filler at ~3–4 s, but the first spoken word of a report still comes at **12–18 s**. Most of that is two steps: writing the tool call (~20 tokens at ~4.3 tok/s) and reading the tool result (~45–80 tokens at ~8 tok/s).
- v2i s1 names a cleared jam, but it can still add "Everything looks normal" at the end (seen once on the Pi). v2h, which only removed that sentence from the data, did not fix it (it also did not clearly hurt tool choice: held 126–127 vs 129).
- One v2i seed (s0) is clearly worse than the other two. The result depends on the seed.
- "set off a warning on site" calls a manual-check alarm instead of asking which alarm. This is borderline: the old data maps "site alarm, we need a check" to manual check.
- The v2 test set is small (63 + 8 cases). It is a check, not a benchmark. The checker is strict about wording; for example, "No action needed" after a cleared jam counts as wrong.
- Nothing is committed. Jira is not updated.

## Files
- `assistant_v2.py`: simulator, teacher, checks, data, v2 eval.
- `finetuning/lora_train.py`: multi-turn rows now train only the last assistant turn. 3-message rows are unchanged.
- `qwen3_cachefix.jinja`: cache-friendly template (v2d).
- `tool_guard.py`, `guard_eval.py`: guard rules and rescoring of saved outputs.
- `backend_facts.py`: backend summary of tool results (v2i). `results_pi/scripts/run_v2i_teacher.ps1`, `run_v2i.ps1`, `run_v2g_rescore.ps1`, `v2i_compare.py`.
- `results_pi/scripts/run_v2*.ps1`, `assistant_latency.py`, `report_latency.py`, `pi_assistant.py` (interactive Pi assistant).
- Logs: `results_pi/logs/run_v2*.log`, `v2_teacher*.log`.
- First attempt, before the dropped-negatives fix: `runs/old_v2a/`, log `run_v2a_aborted.log`.
