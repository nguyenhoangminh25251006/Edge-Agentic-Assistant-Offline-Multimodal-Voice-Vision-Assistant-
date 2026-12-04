"""admission.py — Inbound utterance admission, rate limiting, single in-flight enforcement, and pipeline execution."""

from __future__ import annotations

import asyncio
from collections import deque
import logging
import time
from typing import Any, Callable
import uuid

from schemas.fsm import Action
from slm_pipeline.config import SlmConfig
from slm_pipeline.contracts import (
    Clock,
    EventSink,
    FsmPort,
    IntentClass,
    IntentScore,
    LlmClient,
    LlmError,
    Outcome,
    SlmRequest,
    SlmResult,
    Speaker,
    UtteranceUnmatched,
)
from slm_pipeline.prompt import PromptBuilder, sanitize
from slm_pipeline.scorer import LabelScorer
from slm_pipeline.supervisor import SlmSupervisor
from slm_pipeline.tee import SlmTee
from slm_pipeline.v2kd import V2kdAdapter
from slm_pipeline.validator import OutputValidator, ValidationResult

_LOGGER = logging.getLogger(__name__)


class SlmAdmission:
    """Manages admission of unmatched utterances, executes requests, and enforces cancellation."""

    def __init__(
        self,
        cfg: SlmConfig,
        fsm: FsmPort,
        supervisor: SlmSupervisor,
        prompt_builder: PromptBuilder,
        client: LlmClient,
        scorer: LabelScorer,
        validator: OutputValidator,
        tee: SlmTee,
        speaker: Speaker,
        sink: EventSink,
        clock: Clock,
        logger: logging.Logger | None = None,
        v2kd_adapter: V2kdAdapter | None = None,
        telemetry_provider: Callable[[], dict[str, Any] | None] | None = None,
    ) -> None:
        self._cfg = cfg
        self._fsm = fsm
        self._supervisor = supervisor
        self._prompt_builder = prompt_builder
        self._client = client
        self._scorer = scorer
        self._validator = validator
        self._tee = tee
        self._speaker = speaker
        self._sink = sink
        self._clock = clock
        self._logger = logger or _LOGGER
        self._v2kd = v2kd_adapter
        self._telemetry_provider = telemetry_provider

        # Deduplication LRU: last 64 event_ids
        self._recent_event_ids: deque[str] = deque(maxlen=64)

        # Rate limiting: token bucket tracking timestamps of admitted requests
        self._rate_bucket: deque[float] = deque()

        # In-flight task management (Single in flight)
        self._current_task: asyncio.Task[None] | None = None
        self._current_req_id: str | None = None
        self._cancel_reason: str | None = None

        # Unavailable message cooldown
        self._last_unavailable_spoken_ts: float = 0.0

    def on_matched_command(self) -> None:
        """Invoked on matched commands (stt.intent, ui.command) to cancel in-flight SLM inference."""
        if self._current_task and not self._current_task.done():
            self._logger.debug("Cancelling in-flight SLM inference due to matched command")
            self._cancel_reason = "MATCHED_COMMAND"
            self._current_task.cancel()

    async def on_unmatched(self, ev: UtteranceUnmatched) -> None:
        """Handle incoming unmatched utterance."""
        # 1. Feature flag check
        if not self._cfg.enabled:
            return

        # 2. Deduplication check
        if ev.event_id in self._recent_event_ids:
            self._logger.debug("Dropping duplicate event_id: %s", ev.event_id)
            return
        self._recent_event_ids.append(ev.event_id)

        now_ns = self._clock.now_mono_ns()
        req_id = uuid.uuid4().hex

        # 3. Wake word confirmed check
        if not ev.wake_confirmed:
            await self._sink.publish(
                SlmResult(
                    request_id=req_id,
                    outcome=Outcome.NO_COMMAND,
                    reason="NOT_WAKE_CONFIRMED",
                    model_id="qwen3",
                    prompt_version=self._prompt_builder.version,
                )
            )
            return

        # 4. Input deadline check
        age_ms = (now_ns - ev.ingested_mono_ns) / 1_000_000.0
        if age_ms > self._cfg.max_total_ms:
            await self._sink.publish(
                SlmResult(
                    request_id=req_id,
                    outcome=Outcome.TIMEOUT,
                    reason="STALE_INPUT",
                    model_id="qwen3",
                    prompt_version=self._prompt_builder.version,
                )
            )
            return

        # 5. Supervisor availability check
        status = self._supervisor.status
        if status.state in ("DOWN", "DISABLED"):
            await self._sink.publish(
                SlmResult(
                    request_id=req_id,
                    outcome=Outcome.UNAVAILABLE,
                    reason=f"SUPERVISOR_{status.state}",
                    model_id="qwen3",
                    prompt_version=self._prompt_builder.version,
                )
            )
            now_sec = time.time()
            if (now_sec - self._last_unavailable_spoken_ts) >= self._cfg.unavailable_speak_cooldown_s:
                self._last_unavailable_spoken_ts = now_sec
                await self._speaker.say("SLM_UNAVAILABLE")
            return

        # 6. Rate limiter (token bucket per minute)
        now_sec = time.time()
        while self._rate_bucket and (now_sec - self._rate_bucket[0]) > 60.0:
            self._rate_bucket.popleft()

        if len(self._rate_bucket) >= self._cfg.rate_limit_per_min:
            await self._sink.publish(
                SlmResult(
                    request_id=req_id,
                    outcome=Outcome.RATE_LIMITED,
                    reason="RATE_LIMIT_EXCEEDED",
                    model_id="qwen3",
                    prompt_version=self._prompt_builder.version,
                )
            )
            return
        self._rate_bucket.append(now_sec)

        # 7. Single in flight: cancel existing task (newest wins)
        if self._current_task and not self._current_task.done():
            self._cancel_reason = "NEWEST_WINS"
            self._current_task.cancel()
            try:
                await self._current_task
            except asyncio.CancelledError:
                pass

        # 8 & 9. Launch request task bounded by remaining deadline
        remaining_ms = max(100.0, self._cfg.max_total_ms - age_ms)
        self._cancel_reason = None
        self._current_req_id = req_id

        self._current_task = asyncio.create_task(
            self._execute_request(req_id, ev, remaining_ms)
        )

    async def _execute_request(
        self,
        req_id: str,
        ev: UtteranceUnmatched,
        remaining_ms: float,
    ) -> None:
        """Execute prompt building, inference, scoring, validation, and action dispatch."""
        admitted_mono_ns = self._clock.now_mono_ns()
        admit_latency_ms = (admitted_mono_ns - ev.ingested_mono_ns) / 1_000_000.0

        sanitized_text = sanitize(ev.text)
        if not sanitized_text:
            await self._sink.publish(
                SlmResult(
                    request_id=req_id,
                    outcome=Outcome.NO_COMMAND,
                    reason="EMPTY_AFTER_SANITIZE",
                    model_id="qwen3",
                    prompt_version=self._prompt_builder.version,
                )
            )
            return

        # Snapshot at prompt creation (FsmPort.snapshot() always returns FsmSnapshot)
        snap_prompt = self._fsm.snapshot()
        slm_req = SlmRequest(
            request_id=req_id,
            event_id=ev.event_id,
            text=sanitized_text,
            ingested_mono_ns=ev.ingested_mono_ns,
            admitted_mono_ns=admitted_mono_ns,
            state_at_prompt=snap_prompt.state,
        )

        # Background acknowledgment timer: speak WORKING if still running after ack_after_ms
        ack_task = asyncio.create_task(self._ack_timer(self._cfg.ack_after_ms / 1000.0))

        try:
            async with asyncio.timeout(remaining_ms / 1000.0):
                if self._cfg.decode_mode == "v2kd_chat" and self._v2kd is not None:
                    await self._execute_v2kd(
                        req_id=req_id,
                        ev=ev,
                        slm_req=slm_req,
                        snap_prompt=snap_prompt,
                        admit_latency_ms=admit_latency_ms,
                        ack_task=ack_task,
                    )
                    return

                # 1. Build prompt
                built_prompt = self._prompt_builder.build(sanitized_text, snap_prompt.state)

                # 2. Call LLM
                prefill_start_ns = self._clock.now_mono_ns()
                tokens = await self._client.score_first_token(
                    built_prompt.text,
                    n_probs=self._cfg.llama.n_probs,
                    timeout_s=self._cfg.llama.request_timeout_ms / 1000.0,
                )
                prefill_end_ns = self._clock.now_mono_ns()
                prefill_gen_ms = (prefill_end_ns - prefill_start_ns) / 1_000_000.0

                # 3. Label score
                score = self._scorer.score(tokens)

                # 4. Fresh FSM snapshot at decision time (FsmPort.snapshot() always returns FsmSnapshot)
                val_start_ns = self._clock.now_mono_ns()
                snap_decision = self._fsm.snapshot()
                total_age_ms = (val_start_ns - ev.ingested_mono_ns) / 1_000_000.0

                # 5. Output validator
                vr = self._validator.validate(score, sanitized_text, snap_decision, total_age_ms)
                val_end_ns = self._clock.now_mono_ns()
                validate_ms = (val_end_ns - val_start_ns) / 1_000_000.0
                total_ms = (val_end_ns - ev.ingested_mono_ns) / 1_000_000.0

                action_request_id: str | None = None

                # 6. Dispatch action or spoken feedback
                if vr.outcome == Outcome.ACTION:
                    action_request_id = await self._tee.run(
                        vr, slm_req, score, snap_decision, self._prompt_builder.version
                    )
                elif vr.speak_key:
                    await self._speaker.say(vr.speak_key, **vr.speak_params)
                elif vr.outcome == Outcome.NO_COMMAND:
                    await self._speaker.say("CLARIFY_NONE")

                # 7. Publish slm.result (NO UTTERANCE TEXT!)
                result = SlmResult(
                    request_id=req_id,
                    outcome=vr.outcome,
                    label=vr.label,
                    intent_class=vr.intent_class,
                    p1=score.p1,
                    margin=score.margin,
                    reason=vr.reason,
                    state_at_prompt=snap_prompt.state,
                    state_at_decision=snap_decision.state,
                    latency_ms={
                        "admit": admit_latency_ms,
                        "prefill_gen": prefill_gen_ms,
                        "validate": validate_ms,
                        "total": total_ms,
                    },
                    model_id="qwen3",
                    prompt_version=self._prompt_builder.version,
                    action_request_id=action_request_id,
                )
                await self._sink.publish(result)
                self._supervisor.report_success(total_ms)

        except asyncio.CancelledError:
            reason = self._cancel_reason or "CANCELLED"
            await self._sink.publish(
                SlmResult(
                    request_id=req_id,
                    outcome=Outcome.CANCELLED,
                    reason=reason,
                    model_id="qwen3",
                    prompt_version=self._prompt_builder.version,
                )
            )
            raise
        except asyncio.TimeoutError:
            await self._sink.publish(
                SlmResult(
                    request_id=req_id,
                    outcome=Outcome.TIMEOUT,
                    reason="TOTAL_DEADLINE_EXCEEDED",
                    model_id="qwen3",
                    prompt_version=self._prompt_builder.version,
                )
            )
            self._supervisor.report_failure("TIMEOUT")
        except LlmError as exc:
            self._supervisor.report_failure(exc.kind)
            await self._sink.publish(
                SlmResult(
                    request_id=req_id,
                    outcome=Outcome.ERROR,
                    reason=f"LLM_{exc.kind}",
                    model_id="qwen3",
                    prompt_version=self._prompt_builder.version,
                )
            )
        except Exception as exc:
            self._logger.error("Unexpected error in SLM execution: %s", exc)
            self._supervisor.report_failure("EXCEPTION")
            await self._sink.publish(
                SlmResult(
                    request_id=req_id,
                    outcome=Outcome.ERROR,
                    reason="INTERNAL_ERROR",
                    model_id="qwen3",
                    prompt_version=self._prompt_builder.version,
                )
            )
        finally:
            ack_task.cancel()
            try:
                await ack_task
            except asyncio.CancelledError:
                pass

    async def _execute_v2kd(
        self,
        *,
        req_id: str,
        ev: UtteranceUnmatched,
        slm_req: SlmRequest,
        snap_prompt: Any,
        admit_latency_ms: float,
        ack_task: asyncio.Task[None],
    ) -> None:
        """Execute slm_v2kd ChatML + <tool_call> + tool_guard flow."""
        assert self._v2kd is not None
        telemetry = self._telemetry_provider() if self._telemetry_provider else None
        prompt = self._v2kd.build_prompt(slm_req.text, snap_prompt.state, telemetry)

        gen_start_ns = self._clock.now_mono_ns()
        raw_text = await self._client.generate(
            prompt,
            max_tokens=self._cfg.v2kd.max_tokens,
            temperature=self._cfg.v2kd.temperature,
            stop=["<|im_end|>"],
            timeout_s=self._cfg.llama.request_timeout_ms / 1000.0,
        )
        gen_end_ns = self._clock.now_mono_ns()
        prefill_gen_ms = (gen_end_ns - gen_start_ns) / 1_000_000.0

        parsed = self._v2kd.parse_and_guard(raw_text, slm_req.text, snap_prompt.state)
        snap_decision = self._fsm.snapshot()
        action_request_id: str | None = None
        outcome = Outcome.ANSWER
        label: str | None = None
        intent_class: IntentClass | None = None
        reason = parsed.guard_reason or "V2KD_REPLY"

        if parsed.call is None:
            ack_task.cancel()
            if parsed.guard_reason:
                outcome = Outcome.NO_COMMAND
            reply = parsed.reply_text or "Sorry, I can only help with the conveyor line."
            await self._speaker.say("RAW_TEXT", text=reply)
        else:
            mapped = self._v2kd.map_tool_to_action(parsed.call, snap_decision.state)
            if mapped is not None:
                action, setpoint = mapped
                label = action.value
                intent_class = (
                    IntentClass.DEENERGIZE
                    if action in (Action.STOP, Action.PAUSE)
                    else IntentClass.RECOVERY
                    if action == Action.RECOVER
                    else IntentClass.PARAM
                    if action == Action.SET_SPEED
                    else IntentClass.ENERGIZE
                )
                if action in (Action.START, Action.RESUME) and setpoint is not None and setpoint < 50:
                    # v2kd was trained on RPM (e.g. 20-40); let orchestrator use default setpoint_mms
                    setpoint = None

                if action not in snap_decision.permitted:
                    ack_task.cancel()
                    outcome = Outcome.ILLEGAL_STATE
                    reason = "ILLEGAL_STATE"
                    await self._speaker.say("ILLEGAL_ACTION", action=action.value, state=snap_decision.state)
                else:
                    vr = ValidationResult(
                        outcome=Outcome.ACTION,
                        label=label,
                        intent_class=intent_class,
                        action=action,
                        params={"setpoint_mms": setpoint} if setpoint is not None else {},
                        reason=parsed.guard_reason or "V2KD_TOOL_CALL",
                    )
                    syn_score = IntentScore(
                        label_probs={label: 1.0},
                        mass=1.0,
                        top=[(label, 1.0)],
                        p1=1.0,
                        p2=0.0,
                        margin=1.0,
                    )
                    ack_task.cancel()
                    action_request_id = await self._tee.run(
                        vr, slm_req, syn_score, snap_decision, f"v2kd-{self._cfg.v2kd.short_variant}"
                    )
                    outcome = Outcome.ACTION
                    reason = vr.reason
            else:
                # Read-only / auxiliary tool: return live facts and run 2nd generation turn
                tool_facts: dict[str, Any] = {
                    "ok": True,
                    "tool": parsed.call.get("name"),
                    "state": snap_decision.state.upper(),
                }
                if telemetry:
                    tool_facts.update(telemetry)
                follow_prompt = self._v2kd.build_tool_followup(prompt, parsed.raw_text, tool_facts)
                follow_raw = await self._client.generate(
                    follow_prompt,
                    max_tokens=self._cfg.v2kd.max_tokens,
                    temperature=self._cfg.v2kd.temperature,
                    stop=["<|im_end|>"],
                    timeout_s=self._cfg.llama.request_timeout_ms / 1000.0,
                )
                reply = self._v2kd.clean_reply(follow_raw) or "Status checked."
                ack_task.cancel()
                await self._speaker.say("RAW_TEXT", text=reply)
                outcome = Outcome.ANSWER
                label = str(parsed.call.get("name"))
                intent_class = IntentClass.INFO
                reason = "V2KD_TOOL_INFO"

        total_ms = (self._clock.now_mono_ns() - ev.ingested_mono_ns) / 1_000_000.0
        await self._sink.publish(
            SlmResult(
                request_id=req_id,
                outcome=outcome,
                label=label,
                intent_class=intent_class,
                p1=1.0,
                margin=1.0,
                reason=reason,
                state_at_prompt=snap_prompt.state,
                state_at_decision=snap_decision.state,
                latency_ms={
                    "admit": admit_latency_ms,
                    "prefill_gen": prefill_gen_ms,
                    "validate": 0.0,
                    "total": total_ms,
                },
                model_id="qwen3-v2kd",
                prompt_version=f"v2kd-{self._cfg.v2kd.short_variant}",
                action_request_id=action_request_id,
            )
        )
        self._supervisor.report_success(total_ms)

    async def _ack_timer(self, delay_s: float) -> None:
        if delay_s <= 0:
            return
        try:
            await asyncio.sleep(delay_s)
            await self._speaker.say("WORKING")
        except asyncio.CancelledError:
            pass
