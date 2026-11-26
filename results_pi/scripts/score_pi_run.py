"""Chấm log ab_pi_latency (bộ v3) trên PC: đúng tool VÀ đúng tham số, cùng hàm chấm với GPU (tool_cases.score).

  python score_pi_run.py results_pi/logs/ab_pi_latency_run5.log results_pi/scripts/ab_pi_payloads_v3.json [thermal.log]
AB  : nội dung là JSON (grammar) -> tool_cases.score(case, content)
ABn : tool_calls native          -> tool_cases.score_native(case, {"tool_calls": [...], "text": content})
"""
import json
import re
import statistics as stt
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import tool_cases as T  # noqa: E402


def calls_of(row):
    """tool_calls do server tách (bố cục B), hoặc <tool_call> trong chữ (bố cục C, request không có tools)."""
    if row.get("tool_calls"):
        return row["tool_calls"], row["out"]
    import layout_c as LC
    return LC.parse_text_calls(row["out"])


def score(model, case, row):
    if model == "AB":
        return T.score(case, row["out"])
    calls, text = calls_of(row)
    return T.score_native(case, {"tool_calls": calls, "text": text})


def main(log, payloads, thermal=None):
    cases = json.load(open(payloads, encoding="utf-8"))["cases"]
    rows = [json.loads(line) for line in open(log, encoding="utf-8") if line.startswith("{")]
    out = {"meta": rows[0], "models": {}}
    for m in rows[0]["models"]:
        q = [r for r in rows if r.get("model") == m and r["kind"] == "q" and not r.get("FAILED")]
        warm = [r for r in rows if r.get("model") == m and r["kind"] == "warm"]
        failed = [r for r in rows if r.get("model") == m and r.get("FAILED")]
        scored = [(r, cases[r["q"] - 1], score(m, cases[r["q"] - 1], r)) for r in q]
        need = [(r, c, s) for r, c, s in scored if c["tool"] is not None]
        none = [(r, c, s) for r, c, s in scored if c["tool"] is None]
        wall = [r["wall_s"] for r in q]
        if not q:   # mọi vòng đều crash -> chỉ ghi số crash
            out["models"][m] = {"answers": 0, "rounds_failed": len(failed),
                                "crashes": sum(len(w["crashes"]) for w in warm) + sum(len(f["crashes"]) for f in failed),
                                "crash_list": [c for f in failed for c in f["crashes"]]}
            continue
        out["models"][m] = {
            "answers": len(q), "rounds_failed": len(failed),
            "crashes": sum(len(w["crashes"]) for w in warm) + sum(len(f["crashes"]) for f in failed),
            "correct": f"{sum(s['ok'] for _, _, s in scored)}/{len(scored)}",
            "correct_need_tool": f"{sum(s['ok'] for _, _, s in need)}/{len(need)}",
            "over_trigger": f"{sum(s['over_trigger'] for _, _, s in none)}/{len(none)}",
            "wall_s_median": round(stt.median(wall), 2), "wall_s_p90": round(sorted(wall)[int(0.9 * len(wall)) - 1], 2),
            "wall_s_max": max(wall), "wall_s_mean": round(stt.mean(wall), 2),
            "gen_tokens_mean": round(stt.mean(r["pred_n"] for r in q), 1),
            "gen_tps_median": round(stt.median(r["pred_tps"] for r in q), 2),
            "prompt_tokens_median": stt.median(r["prompt_n"] for r in q),
            "warm_prefix_s": [w["wall_s"] for w in warm], "warm_prefix_tokens": [w["prompt_n"] for w in warm],
            "env_start": [w["env"] for w in warm], "env_end": [w["env_end"] for w in warm],
            "wrong": sorted({(c["id"], c["text"], c["state"], c["tool"],
                              (calls_of(r)[0] or [{}])[0].get("name") if m != "AB" else r["out"][:120])
                             for r, c, s in scored if not s["ok"]}),
        }
    if thermal:
        temps, clks, flags = [], [], set()
        for line in open(thermal, encoding="utf-8"):
            t = re.search(r"temp=([\d.]+)", line)
            c = re.search(r"=(\d+)\s+throttled", line)
            f = re.search(r"throttled=(0x[0-9a-f]+)", line)
            if t:
                temps.append(float(t.group(1)))
            if c:
                clks.append(int(c.group(1)) // 10**6)
            if f:
                flags.add(f.group(1))
        out["thermal"] = {"temp_max_c": max(temps), "clk_min_mhz": min(clks), "clk_below_1400_samples": sum(c < 1400 for c in clks),
                          "samples": len(clks), "throttle_flags_seen": sorted(flags)}
    print(json.dumps(out, indent=1, ensure_ascii=False))
    return out


if __name__ == "__main__":
    main(*sys.argv[1:])
