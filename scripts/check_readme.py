"""Run the exact local example twice, with a synthetic WAV and disposable stack."""

import os
import subprocess
import tempfile
import wave
from pathlib import Path

readme = Path("README.md").read_text()
start = "<!-- example:import-search -->\n```bash\n"
if readme.count(start) != 1:
    raise SystemExit("Expected one import/search example")
script, end, _ = readme.split(start)[1].partition("\n```")
if not end:
    raise SystemExit("Missing closing fence")
with tempfile.TemporaryDirectory() as directory:
    path = Path(directory) / "sample.wav"
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", ""))
        stream.writeframes(bytes(3200))
    outputs = []
    for _ in range(2):
        result = subprocess.run(
            ["bash", "-eu", "-c", script],
            env={**os.environ, "DEMO_WAV": str(path)},
            check=True,
            text=True,
            stdout=subprocess.PIPE,
            timeout=60,
        )
        outputs.append(result.stdout)
    if (
        outputs[0] != outputs[1]
        or "archive://" not in outputs[0]
        or "WAV совпадает с оригиналом" not in outputs[0]
        or "Поставка во вторник." not in outputs[0]
    ):
        raise SystemExit("README replay did not return the same citation")
    print(outputs[0])
