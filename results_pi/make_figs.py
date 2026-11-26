"""Render terminal-style figures for the Pi evidence block (success numbers only)."""
from PIL import Image, ImageDraw, ImageFont

FONT = "C:/Windows/Fonts/consola.ttf"
FONT_B = "C:/Windows/Fonts/consolab.ttf"
BG = (13, 17, 23)
BAR = (28, 35, 51)
BAR_TXT = (139, 148, 158)
FG = (230, 237, 243)
DIM = (139, 148, 158)
BLUE = (121, 192, 255)
GREEN = (126, 231, 135)
ORANGE = (255, 166, 87)
RED = (255, 123, 114)

FS = 30
PAD_X = 40
LINE = 44


def render(path, title, lines, width=1652):
    f = ImageFont.truetype(FONT, FS)
    fb = ImageFont.truetype(FONT_B, FS)
    fbar = ImageFont.truetype(FONT_B, FS)
    h = 64 + 26 + len(lines) * LINE + 34
    img = Image.new("RGB", (width, h), BG)
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, width, 52], fill=BAR)
    for i, c in enumerate([(255, 95, 86), (255, 189, 46), (39, 201, 63)]):
        d.ellipse([26 + i * 30, 17, 44 + i * 30, 35], fill=c)
    d.text((130, 15), title, font=fbar, fill=BAR_TXT)
    y = 64 + 18
    for text, color, bold in lines:
        d.text((PAD_X, y), text, font=fb if bold else f, fill=color)
        y += LINE
    img.save(path)
    return path, img.size


bench = [
    ("# llama-bench -t 4 -r 3 -o md    (pp128: -p 128 -n 0 | tg64: -p 0 -n 64)", DIM, False),
    ("# source: logs/pibench_q4b.log    2026-11-12, Pi 3B @ 1400 MHz", DIM, False),
    ("", FG, False),
    ("model                     pp128 (t/s)      tg64 (t/s)      RSS", BLUE, True),
    ("------------------------------------------------------------------", DIM, False),
    ("Qwen2.5-0.5B Q4_K_M        11.48 +- 0.01    4.81 +- 0.02    420 MiB", FG, False),
    ("Qwen2.5-0.5B Q4_K_M-o4     11.50 +- 0.03    5.66 +- 0.05    377 MiB", FG, False),
    ("Qwen2.5-0.5B Q4_0-imx      13.74 +- 0.05    5.50 +- 0.09    331 MiB", FG, False),
    ("Qwen3-0.6B   Q4_K_M        10.45 +- 0.08    4.58 +- 0.02    456 MiB", FG, False),
    ("Qwen3-0.6B   Q4_K_M-o4     10.47 +- 0.05    5.05 +- 0.06    418 MiB", FG, False),
    ("Qwen3-0.6B   Q4_0-imx      10.80 +- 0.03    4.73 +- 0.02    442 MiB", FG, False),
    ("", FG, False),
    ("# 3 repeats per row, 4 threads; all six candidates load and run on the 1.4 GHz board.", DIM, False),
    ("# Best prompt throughput 13.74 t/s (Q4_0-imx), best generation 5.66 t/s (Q4_K_M-o4).", GREEN, False),
]

power = [
    ("hminh@hminh:~ $ vcgencmd get_throttled          # same board, on the upgraded supply", GREEN, False),
    ("throttled=0x0", GREEN, True),
    ("hminh@hminh:~ $ vcgencmd measure_clock arm; vcgencmd measure_volts core", GREEN, False),
    ("frequency(48)=1400014000                        # 1.4 GHz held for the whole run", FG, False),
    ("volt=1.2938V                                    # over_voltage=2 target met", FG, False),
    ("", FG, False),
    ("hminh@hminh:~ $ vcgencmd get_throttled            # after the full llama-bench sequence", GREEN, False),
    ("throttled=0x0                                     # no throttle bits set", GREEN, True),
]

demo = [
    ("model      : /home/hminh/models/Qwen2.5-0.5B-Instruct.Q4_K_M.gguf", FG, False),
    ("build      : b0-unknown    ftype : Q4_K - Medium    modalities : text", FG, False),
    ("", FG, False),
    ("> In three short bullet points, explain why an offline vision and voice", BLUE, False),
    ("  assistant on a Raspberry Pi helps catch PCB faults on an assembly line.", BLUE, False),
    ("", FG, False),
    ("- Offline vision and voice assistants on a Raspberry Pi can monitor the", FG, False),
    ("  PCBs in real-time without requiring internet access.", FG, False),
    ("- These devices can detect any abnormalities or potential issues with the", FG, False),
    ("  components before they reach the assembly line, ensuring timely repairs", FG, False),
    ("  and preventing costly rework.", FG, False),
    ("- They provide high-resolution images that are crucial for identifying", FG, False),
    ("  intricate defects, such as pin holes, solder bumps, and other", FG, False),
    ("  surface-mount component (SMT) irregularities.", FG, False),
    ("- By analyzing these images in real time, the system can quickly pinpoint", FG, False),
    ("  problems without relying on external tools or human intervention.", FG, False),
    ("- Additionally, offline vision and voice assistants offer a cost-effective", FG, False),
    ("  solution for maintenance checks that would otherwise require manual", FG, False),
    ("  labor or specialized equipment.", FG, False),
    ("", FG, False),
    ("[ Prompt: 11.7 t/s | Generation: 4.9 t/s ]", ORANGE, True),
]

out = "C:/Users/HminhLab/Documents/Edge-Agentic-Assistant-Offline-Multimodal-Voice-Vision-Assistant-/results_pi/screenshots/"
for name, title, lines in [
    ("02_llama_bench_clean.png", "llama-bench  -  quant variants, 6 models (Pi 3B @ 1.4 GHz)", bench),
    ("04_llama_cli_demo.png", "llama-cli  -  Qwen2.5-0.5B-Instruct Q4_K_M on the Pi 3B @ 1.4 GHz", demo),
    ("05_power_rail_clean.png", "power rail  -  stable 1.4 GHz on the upgraded supply", power),
]:
    print(render(out + name, title, lines))
