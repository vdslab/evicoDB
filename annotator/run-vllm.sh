#!/bin/bash
# Serve a model with vLLM on this machine's GPU, then run extract.py against it (--backend openai).
# Used as the command of a Cloud Run GPU job on the vllm/vllm-openai image (see docs/cloud-run.md);
# works the same on any GPU machine with vLLM installed (e.g. DGX Spark).
#
# Usage: run-vllm.sh <model> [extract.py args...]
#   <model>: a Hugging Face id (e.g. google/gemma-4-E4B-it) or a local directory of weights
# Env: MAX_MODEL_LEN (default 32768), VLLM_STARTUP_TIMEOUT seconds (default 1800)
set -uo pipefail

MODEL=${1:?Usage: run-vllm.sh <model> [extract.py args...]}
shift
cd "$(dirname "$0")"

# The vLLM image has pydantic and httpx; extract.py also loads .env with python-dotenv
python3 -c "import dotenv" 2>/dev/null || pip install -q python-dotenv==1.2.2

# Own process group, so vLLM and its engine process can be stopped together
setsid vllm serve "$MODEL" --max-model-len "${MAX_MODEL_LEN:-32768}" --port 8000 &
VLLM_PID=$!

# Stop vLLM on exit. While it is loading weights it can ignore SIGTERM, and waiting on it then hung a
# Cloud Run GPU job for 1h50m (2026-12-12), so after 30s the whole group is killed
stop_vllm() {
    kill -TERM -- -"$VLLM_PID" 2>/dev/null || return 0
    for _ in $(seq 30); do
        kill -0 "$VLLM_PID" 2>/dev/null || return 0
        sleep 1
    done
    echo "vLLM did not stop within 30s; killing it" >&2
    kill -KILL -- -"$VLLM_PID" 2>/dev/null
}
trap stop_vllm EXIT

# Wait until the server answers (first start downloads the weights)
python3 - "$VLLM_PID" "${VLLM_STARTUP_TIMEOUT:-1800}" <<'EOF' || exit 1
import os, sys, time, urllib.request
pid, timeout = int(sys.argv[1]), int(sys.argv[2])
start = time.time()
while time.time() - start < timeout:
    try:
        os.kill(pid, 0)
    except OSError:
        sys.exit("vLLM exited before it was ready")
    try:
        urllib.request.urlopen("http://localhost:8000/health", timeout=5)
        print(f"vLLM ready after {time.time() - start:.0f}s", flush=True)
        sys.exit(0)
    except Exception:
        time.sleep(5)
sys.exit(f"vLLM was not ready within {timeout}s")
EOF

OPENAI_BASE_URL=http://localhost:8000/v1 python3 extract.py --backend openai --model "$MODEL" "$@"
