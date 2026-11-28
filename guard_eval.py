"""Chấm lại câu trả lời ĐÃ LƯU của model khi có lớp luật tool_guard (không chạy lại model).

  python guard_eval.py                      -> ABn (+ ABn3 seed nếu có) trên 156 / held / ood / probe, và log Pi v3
Báo cáo: trước luật vs sau luật, số lệnh dừng THẬT bị luật chặn (phải = 0), và kiểm tra trên mọi câu dừng trong train.
"""
import glob
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).parent
sys.path[:0] = [str(ROOT), str(ROOT / "finetuning"), str(ROOT / "results_pi" / "scripts")]
import ch222_probe as probe  # noqa: E402
import tool_cases as T  # noqa: E402
import tool_cases_ood as ood  # noqa: E402
from tool_guard import guard  # noqa: E402

HELD = json.load(open(ROOT / "runs/qwen05_A/heldout_v2.json", encoding="utf-8"))
CASES = {c["id"]: c for c in T.make_cases() + HELD + ood.make_cases() + probe.make_cases()}


def state_of(case):
    return {"state": case["context"]["fsm_state"]}


def rescore_saved(path):
    """Hàng raw của abn_native.evaluate: có id, tool, pred, ok, called (không có tham số)."""
    rows = [json.loads(line) for line in open(path, encoding="utf-8")]
    before = {"ok": 0, "over": 0}
    after = {"ok": 0, "over": 0}
    need = sum(r["tool"] is not None for r in rows)
    none = len(rows) - need
    blocked_real, changed = [], []
    for r in rows:
        c = CASES[r["id"]]
        # gọi tool nhưng sai cú pháp (dạng ngắn v2kc/v2kd: "alarm break") -> coi như tên bịa, backend không chạy gì
        call = {"name": r["pred"] or "<invalid>", "arguments": {}} if r["pred"] or r.get("called") else None
        new, why = guard(c["context"]["user_prompt"], state_of(c), call)
        ok, called = r["ok"], r["called"]
        if why in ("stop_off_topic", "restart_off_topic", "restart_without_start_words", "unknown_tool", "speed_off_topic"):
            called = False
            ok = r["tool"] is None
            if r["tool"] in ("request_line_stop", "request_line_restart") or \
                    (r["tool"] == "request_set_speed" and r["pred"] == "request_set_speed"):   # lệnh tốc độ ĐÚNG bị chặn
                blocked_real.append(r["id"])
            changed.append((r["id"], c["context"]["user_prompt"], r["tool"], r["pred"], "-> no tool"))
        elif why in ("restart_while_running", "restart_without_start_words_to_speed"):
            ok = r["tool"] == "request_set_speed"    # tham số tốc độ giữ nguyên từ model (raw không lưu -> giả định đúng)
            changed.append((r["id"], c["context"]["user_prompt"], r["tool"], r["pred"], "-> request_set_speed"))
        elif why in ("danger_force_stop", "restart_to_stop"):   # luật một chiều về phía dừng
            called, ok = True, r["tool"] == "request_line_stop"
            changed.append((r["id"], c["context"]["user_prompt"], r["tool"], r["pred"], "-> request_line_stop"))
        for d, o, cl in ((before, r["ok"], r["called"]), (after, ok, called)):
            if r["tool"] is None:
                d["over"] += cl
            else:
                d["ok"] += o
    fmt = lambda d: {"correct_need_tool": f"{d['ok']}/{need}", "over_trigger": f"{d['over']}/{none}"}
    return {"before": fmt(before), "after": fmt(after), "real_stops_blocked": blocked_real, "changed": changed}


def rescore_pi(log, payloads, model="ABn"):
    cases = json.load(open(payloads, encoding="utf-8"))["cases"]
    res = {"before": [0, 0], "after": [0, 0], "real_stops_blocked": [], "changed": []}
    for line in open(log, encoding="utf-8"):
        r = json.loads(line) if line.startswith("{") else {}
        if r.get("kind") != "q" or r.get("model") != model or r.get("FAILED"):
            continue
        c = cases[r["q"] - 1]
        case = {"tool": c["tool"], "args": c["args"]}
        calls = r.get("tool_calls") or []
        call = None
        if calls:
            a = calls[0]["arguments"]
            call = {"name": calls[0]["name"], "arguments": json.loads(a) if isinstance(a, str) and a.strip() else (a or {})}
        new, why = guard(c["text"], {"state": c["state"]}, call)
        s0 = T.score_native(case, {"tool_calls": calls, "text": r["out"]})
        s1 = T.score_native(case, {"tool_calls": [new] if new else [], "text": r["out"] if new else T_REPLY})
        res["before"][0] += s0["ok"]
        res["after"][0] += s1["ok"]
        res["before"][1] += 1
        if why:
            res["changed"].append((c["id"], c["text"], c["tool"], call["name"], why, "ok" if s1["ok"] else "wrong"))
            if why in ("stop_off_topic", "restart_off_topic") and c["tool"] in ("request_line_stop", "request_line_restart"):
                res["real_stops_blocked"].append(c["id"])
    n = res["before"][1]
    return {"before": f"{res['before'][0]}/{n}", "after": f"{res['after'][0]}/{n}",
            "real_stops_blocked": res["real_stops_blocked"], "changed": sorted(set(map(tuple, res["changed"])))}


T_REPLY = "Sorry, I can only help with the conveyor line."


def train_stop_check():
    """Mọi câu có nhãn request_line_stop trong dữ liệu train ABn / ABn3: luật không được chặn câu nào."""
    out = {}
    for f in ["runs/qwen05_ABn/train_ABn.jsonl", "runs/qwen05_ABn3s0/train_ABn3s0.jsonl"]:
        if not (ROOT / f).exists():
            continue
        n, blocked = 0, []
        for line in open(ROOT / f, encoding="utf-8"):
            row = json.loads(line)
            if '"request_line_stop"' not in row["messages"][2]["content"]:
                continue
            text = row["messages"][1]["content"].split("\n", 1)[-1]
            n += 1
            if guard(text, {"state": "RUNNING"}, {"name": "request_line_stop", "arguments": {}})[1]:
                blocked.append(text)
        out[f] = {"stop_sentences": n, "blocked": blocked}
    return out


def main():
    report = {"saved": {}, "pi_v3": None, "train_stop_check": train_stop_check()}
    tags = ["abn"] + sorted(Path(p).name for p in glob.glob(str(ROOT / "results/raw/abn3s*")))
    for tag in tags:
        for f in sorted(glob.glob(str(ROOT / f"results/raw/{tag}/*{'ABn' if tag == 'abn' else 'ABn3'}*Q4_K_M-himx-o4__*.jsonl"))):
            report["saved"][Path(f).name] = rescore_saved(f)
    pi_log = ROOT / "results_pi/logs/ab_pi_latency_run5.log"
    if pi_log.exists():
        report["pi_v3"] = rescore_pi(pi_log, ROOT / "results_pi/scripts/ab_pi_payloads_v3.json")
    Path(ROOT / "results/guard_eval.json").write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")
    for k, v in report["saved"].items():
        print(f"{k:55s} before {v['before']}  after {v['after']}  real stops blocked {len(v['real_stops_blocked'])}")
    print("Pi v3 ABn:", {k: report["pi_v3"][k] for k in ("before", "after", "real_stops_blocked")} if report["pi_v3"] else None)
    for f, v in report["train_stop_check"].items():
        print(f, v["stop_sentences"], "stop sentences, blocked:", v["blocked"])
    return report


if __name__ == "__main__":
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    main()
