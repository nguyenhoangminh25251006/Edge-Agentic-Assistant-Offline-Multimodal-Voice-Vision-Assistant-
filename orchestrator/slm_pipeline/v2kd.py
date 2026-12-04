"""v2kd.py — Adapter for the slm_v2kd conversational + <tool_call> model."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from schemas.fsm import Action
from slm_pipeline import short_calls as sc
from slm_pipeline.config import V2kdConfig
from slm_pipeline.tool_guard import OUT_OF_SCOPE_REPLY, guard

_THINK_RE = re.compile(r"<think>.*?</think>", re.S)


@dataclass(frozen=True)
class V2kdParsed:
    """Result of parsing and guarding a single slm_v2kd generation."""

    raw_text: str
    call: dict[str, Any] | None
    reply_text: str | None
    guard_reason: str | None = None
    unreadable_call: bool = False


class V2kdAdapter:
    """Formats qwen3_compact prompts, parses short tool calls, and applies tool_guard."""

    def __init__(self, sys_prompt: str, cfg: V2kdConfig) -> None:
        self._sys_prompt = sys_prompt.strip()
        self._cfg = cfg
        if sc.VARIANT != str(cfg.short_variant):
            sc.set_variant(str(cfg.short_variant))

    @classmethod
    def from_resources(cls, resource_dir: Path, cfg: V2kdConfig) -> V2kdAdapter:
        sys_path = resource_dir / cfg.sys_prompt_file
        if not sys_path.is_file():
            raise FileNotFoundError(f"v2kd system prompt not found: {sys_path}")
        return cls(sys_path.read_text(encoding="utf-8"), cfg)

    @property
    def sys_prompt(self) -> str:
        return self._sys_prompt

    @staticmethod
    def format_state_line(state: str, telemetry: dict[str, Any] | None = None) -> str:
        st = state.upper()
        if not telemetry:
            return f"Live: state={st} speed=0rpm current=0mA temp=25.0C."
        speed = int(round(float(telemetry.get("speed_mms", 0))))
        current = int(round(float(telemetry.get("current_ma", 0))))
        temp_c = float(telemetry.get("temp_c", 25.0))
        return f"Live: state={st} speed={speed}rpm current={current}mA temp={temp_c:.1f}C."

    def build_prompt(
        self,
        user_text: str,
        state: str,
        telemetry: dict[str, Any] | None = None,
    ) -> str:
        """Render prompt matching qwen3_compact.jinja."""
        state_line = self.format_state_line(state, telemetry)
        return (
            f"<|im_start|>system\n{self._sys_prompt}<|im_end|>\n"
            f"<|im_start|>user\n{state_line}\n{user_text}<|im_end|>\n"
            f"<|im_start|>assistant\n"
        )

    def build_tool_followup(
        self,
        user_prompt: str,
        assistant_raw: str,
        tool_result: dict[str, Any],
    ) -> str:
        """Append assistant tool call and tool response per qwen3_compact.jinja."""
        tool_json = json.dumps(tool_result, separators=(",", ":"))
        return (
            f"{user_prompt}{assistant_raw}<|im_end|>\n"
            f"<|im_start|>tool\n{tool_json}<|im_end|>\n"
            f"<|im_start|>assistant\n"
        )

    @staticmethod
    def clean_reply(raw_text: str) -> str:
        cleaned = _THINK_RE.sub("", raw_text or "")
        if "</think>" in cleaned:
            cleaned = cleaned.split("</think>")[-1]
        return cleaned.replace("<|im_end|>", "").strip()

    def parse_and_guard(self, raw_text: str, user_text: str, state: str) -> V2kdParsed:
        cleaned = self.clean_reply(raw_text)
        m = sc.CALL_RE.search(cleaned)
        call: dict[str, Any] | None = None
        if m:
            parsed = sc.parse_one(m.group(1))
            if parsed.get("name"):
                call = parsed

        if cleaned.lstrip().startswith("<") and call is None:
            return V2kdParsed(
                raw_text=cleaned,
                call=None,
                reply_text=OUT_OF_SCOPE_REPLY,
                guard_reason="unreadable_tool_call",
                unreadable_call=True,
            )

        guarded, why = guard(user_text, {"state": state.upper()}, call)
        if call is None and guarded is None:
            return V2kdParsed(
                raw_text=cleaned,
                call=None,
                reply_text=cleaned or OUT_OF_SCOPE_REPLY,
                guard_reason=why,
            )

        if guarded is None:
            reply = OUT_OF_SCOPE_REPLY
            if why == "restart_without_start_words" and not re.search(
                r"\b(belt|line|conveyor|machine|motor|speed|rpm|\d+)\b", user_text, re.I
            ):
                reply = "Sorry, I can't help with that. I can monitor and control the conveyor."
            return V2kdParsed(
                raw_text=cleaned,
                call=None,
                reply_text=reply,
                guard_reason=why,
            )

        return V2kdParsed(
            raw_text=cleaned,
            call=guarded,
            reply_text=None,
            guard_reason=why,
        )

    @staticmethod
    def map_tool_to_action(call: dict[str, Any], state: str) -> tuple[Action, int | None] | None:
        name = call.get("name")
        args = call.get("arguments") or {}
        if name == "request_line_stop":
            return (Action.STOP, None)
        if name == "request_set_speed":
            val = args.get("target_speed_rpm")
            return (Action.SET_SPEED, int(val) if val is not None else None)
        if name == "request_line_restart":
            val = args.get("target_speed_rpm")
            action = Action.RESUME if state.lower() == "paused" else Action.START
            return (action, int(val) if val is not None else None)
        if name == "acknowledge_alarm":
            return (Action.RECOVER, None)
        return None
