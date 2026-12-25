"""Put the recorded run and benchmark totals into one self-contained index.html."""

import json
from pathlib import Path

HERE = Path(__file__).resolve().parent


def embed(data) -> str:
    return json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")


bench_file = HERE.parent / "blind-results-en.json"
bench = None
if bench_file.exists():
    data = json.loads(bench_file.read_text(encoding="utf-8"))
    bench = {"cases": data["cases"], "totals": data["totals"]}
run = json.loads((HERE / "run.json").read_text(encoding="utf-8"))
html = (HERE / "template.html").read_text(encoding="utf-8")
(HERE / "index.html").write_text(html.replace("__RUN__", embed(run)).replace("__BENCH__", embed(bench)), encoding="utf-8")
print("index.html written, bench:", bool(bench))
