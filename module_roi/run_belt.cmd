@echo off
rem Continuous belt + shield check on the lab laptop. Ctrl+C stops the belt.
cd /d "%~dp0"
D:\cv\.venv\Scripts\python.exe belt_inspect.py --onnx D:\cv\runs\module_v4\weights\best_416.onnx --pi-dir C:\Users\Admin\Documents\Edge-Agentic-Assistant\repo\embedded\pi --link COM6 --show
