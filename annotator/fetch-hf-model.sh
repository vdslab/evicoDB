#!/bin/bash
# Copy a Hugging Face model repo into a GCS folder, streaming each file from Hugging Face straight into
# `gcloud storage cp -` so no local disk is needed (a Gemma 4 26B/31B shard is ~46GiB, more than
# Cloud Run's in-memory filesystem). Each large file's sha256 is checked against Hugging Face's LFS id.
# Files already in GCS with the right size are skipped, so a stopped run can simply be started again.
#
# Usage: fetch-hf-model.sh <hf model id> <gs:// destination folder>
#   e.g. fetch-hf-model.sh google/gemma-4-26B-A4B-it gs://vdslab-evico/models/google/gemma-4-26B-A4B-it
# Needs gcloud and Python 3 (the google/cloud-sdk:slim image has no python3, so gcloud's bundled Python is used).
# Env: HF_TOKEN for gated models (optional).
set -euo pipefail

MODEL=${1:?Usage: fetch-hf-model.sh <hf model id> <gs:// destination>}
DEST=${2:?Usage: fetch-hf-model.sh <hf model id> <gs:// destination>}
DEST=${DEST%/}
ATTEMPTS=3
PY=$(command -v python3 || echo /usr/lib/google-cloud-sdk/platform/bundledpythonunix/bin/python3)

# One line per file: <path> <size> <sha256 or ->
FILES=$("$PY" - "$MODEL" <<'EOF'
import json, os, sys, urllib.request
req = urllib.request.Request(f"https://huggingface.co/api/models/{sys.argv[1]}/tree/main?recursive=true")
if os.environ.get("HF_TOKEN"):
    req.add_header("Authorization", f"Bearer {os.environ['HF_TOKEN']}")
for f in json.load(urllib.request.urlopen(req, timeout=60)):
    if f["type"] == "file":
        print(f["path"], f["size"], (f.get("lfs") or {}).get("oid", "-"))
EOF
)
echo "$MODEL: $(echo "$FILES" | wc -l | tr -d ' ') files, $(echo "$FILES" | awk '{s+=$2} END {printf "%.1f GiB", s/2^30}')"

# Stream one file to stdout, writing its sha256 to $2 when the whole file has been read
stream() {
    "$PY" - "$MODEL" "$1" "$2" <<'EOF'
import hashlib, os, sys, urllib.request
model, path, sha_file = sys.argv[1:]
req = urllib.request.Request(f"https://huggingface.co/{model}/resolve/main/{path}")
if os.environ.get("HF_TOKEN"):
    req.add_header("Authorization", f"Bearer {os.environ['HF_TOKEN']}")
h = hashlib.sha256()
with urllib.request.urlopen(req, timeout=300) as r:
    while chunk := r.read(8 << 20):
        h.update(chunk)
        sys.stdout.buffer.write(chunk)
sys.stdout.buffer.flush()
with open(sha_file, "w") as f:
    f.write(h.hexdigest())
EOF
}

while read -r path size sha; do
    obj="$DEST/$path"
    have=$(gcloud storage ls -l "$obj" 2>/dev/null | awk 'NR==1 {print $1}' || true)
    if [ "$have" = "$size" ]; then
        echo "skip $path (already there)"
        continue
    fi
    for attempt in $(seq 1 $ATTEMPTS); do
        start=$(date +%s)
        rm -f /tmp/sha
        if stream "$path" /tmp/sha | gcloud storage cp --quiet - "$obj" \
            && [ -s /tmp/sha ] && { [ "$sha" = "-" ] || [ "$(cat /tmp/sha)" = "$sha" ]; }; then
            secs=$(( $(date +%s) - start ))
            echo "copied $path ($(awk -v s="$size" -v t="$secs" 'BEGIN {printf "%.2f GiB in %ds, %.0f MB/s", s/2^30, t, s/1e6/(t>0?t:1)}'))"
            continue 2
        fi
        echo "failed $path (attempt $attempt/$ATTEMPTS)" >&2
        gcloud storage rm --quiet "$obj" 2>/dev/null || true
        sleep $((attempt * 30))
    done
    echo "giving up on $path" >&2
    exit 1
done <<< "$FILES"
echo "done: $DEST"
