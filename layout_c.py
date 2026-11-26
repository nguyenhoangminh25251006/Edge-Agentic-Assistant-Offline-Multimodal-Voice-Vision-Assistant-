"""Bố cục C: system prompt + danh sách tool GỌN (một dòng mỗi tool) thay cho ~866 token JSON schema của 11 tool.

Chỉ dùng cho model ĐÃ fine-tune (đã học 11 tool). Phần cố định của prompt ngắn đi ~4 lần -> KV cache ngắn ->
trên Pi mỗi lệnh nhanh hơn (Qwen3 bị chậm nặng ở KV dài) và làm nóng cache khi bật server nhanh hơn.
Request gửi KHÔNG có "tools", nên server trả <tool_call>{...}</tool_call> trong chữ; parse_text_calls tách ra
(orchestrator trên máy thật làm y hệt).
"""
import json
import os
import re

import tool_cases as T

SYSTEM = ("You supervise a conveyor line. The current machine state is given at the start of each user message. "
          "Call a tool only when one of the tools can do what the user asks; otherwise answer in one short sentence.")


HINTS = {"query_blackbox_logs": "past history", "get_live_telemetry": "right now"}   # C2: cặp dễ nhầm duy nhất


def compact_tools(tools=None, hints=False):
    lines = []
    for t in tools or T.TOOLS:
        f = t["function"]
        req = set(f["parameters"].get("required", []))
        args = []
        for k, v in f["parameters"]["properties"].items():
            typ = "|".join(v["enum"]) if "enum" in v else {"integer": "int", "string": "text"}.get(v["type"], v["type"])
            opt = f"={v['default']}" if "default" in v else ("" if k in req else "?")
            args.append(f"{k}: {typ}{opt}")
        hint = f"  # {HINTS[f['name']]}" if hints and f["name"] in HINTS else ""
        lines.append(f"- {f['name']}({', '.join(args)}){hint}")
    return "Tools:\n" + "\n".join(lines)


_TAIL = '\nTo call a tool reply only: <tool_call>{"name": ..., "arguments": {...}}</tool_call>'
SYSTEM_C = SYSTEM + "\n" + compact_tools() + _TAIL
SYSTEM_C2 = SYSTEM + "\n" + compact_tools(hints=True) + _TAIL   # C2 = C + gợi ý "past history" / "right now"


COMPACT = os.environ.get("V2_COMPACT") == "1"   # v2f: "State: RUNNING" (8 token thay vì 41 cho cả câu hỏi ngắn)


def msgs(state, q, hints=False):
    s = state["state"] if COMPACT else json.dumps(state, separators=(",", ":"))
    return [{"role": "system", "content": SYSTEM_C2 if hints else SYSTEM_C}, {"role": "user", "content": f"State: {s}\n{q}"}]


_CALL_RE = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.S)


def parse_text_calls(text):
    """-> (danh sách {"name","arguments"}, phần chữ còn lại). JSON hỏng -> name None (chấm là sai)."""
    calls = []
    for m in _CALL_RE.finditer(text or ""):
        try:
            obj = json.loads(m.group(1))
            calls.append({"name": obj.get("name"), "arguments": obj.get("arguments") or {}})
        except json.JSONDecodeError:
            calls.append({"name": None, "arguments": {}})
    return calls, _CALL_RE.sub("", text or "").strip()


if __name__ == "__main__":
    print(SYSTEM_C)
    print(parse_text_calls('<tool_call>\n{"name": "request_line_stop", "arguments": {"reason": "x"}}\n</tool_call>'))
