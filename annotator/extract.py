#!/usr/bin/env python3
import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Literal
from dotenv import load_dotenv
from pydantic import BaseModel, Field

# Load environment variables from annotator/.env if present
script_dir = Path(__file__).resolve().parent
load_dotenv(script_dir / ".env")

# Retries of a whole file (e.g. invalid JSON); HTTP errors are first retried inside the SDK
MAX_ATTEMPTS = 3
RETRY_WAIT_SECONDS = 10
# Per-request timeout and SDK retries with exponential backoff, so a 429 (TPM quota) never hangs a run
DEFAULT_TIMEOUT_SECONDS = 600
API_ATTEMPTS = 5
RETRY_STATUS_CODES = [429, 500, 502, 503, 504]
# Fixed generation settings so a run can be reproduced; vary --seed to get independent runs for consensus.py
TEMPERATURE = 0.0
DEFAULT_SEED = 1
DEFAULT_MODEL = "gemini-3.8-flash"
# --backend openai: an OpenAI-compatible server such as vLLM (Cloud Run GPU, DGX Spark) or Ollama
DEFAULT_OPENAI_BASE_URL = "http://localhost:8000/v1"
# Output cap for --backend openai: Gemini's longest lung output is about 6,200 tokens, so only a model
# stuck repeating itself reaches it (without a cap it writes until the context limit and the request times out)
DEFAULT_MAX_TOKENS = 8192


class OutputTruncated(ValueError):
    """The output hit the token cap. With temperature 0 a retry repeats the same output, so it is not retried.
    Carries the partial output so it can be saved to tell a loop from a merely long answer."""

    def __init__(self, message: str, partial_output: str = ""):
        super().__init__(message)
        self.partial_output = partial_output


# Response schema: only what the model reads from the text.
# Run metadata (model, prompt version, source file, token usage) is added by this script.
class Diagnoses(BaseModel):
    diagnosis: str = Field(
        ..., description="Diagnosis name as in the ICD-O coding line (or the heading)"
    )
    icd_o: Optional[str] = Field(
        None, description="ICD-O morphology/behavior code (e.g., 8253/3)"
    )
    major_classifications: Optional[str] = Field(
        None, description="Major classification, e.g., Adenocarcinoma"
    )
    organs: Optional[str] = Field(None, description="Target organ, e.g., Lung")
    # Allowed values follow the ground truth (label/example-label.csv)
    primary_metastasis: Optional[Literal["Primary", "Metastasis"]] = Field(
        None, description="Whether primary or metastasis"
    )
    origin: Optional[
        Literal["Epithelial", "Non-epithelial", "Mixed", "Tumor-like"]
    ] = Field(None, description="Histological origin")
    malignancy: Optional[Literal["Benign", "Malignant", "Various"]] = Field(
        None, description="Benign (ICD-O /0), Malignant (ICD-O /3); otherwise judged from the text"
    )


class Finding(BaseModel):
    method: Optional[str] = Field(
        None, description="Testing method, e.g., IHC, Genetic test"
    )
    molecule_name: str = Field(
        ..., description="Molecule or marker name, e.g., TTF-1, CK7, KRAS"
    )
    result: str = Field(
        ...,
        description="Raw result description, e.g., Positive, Negative, focal positive",
    )
    result_normalized: Optional[
        Literal[
            "positive",
            "negative",
            "focal_positive",
            "rare",
            "positive_subset",
            "altered",
            "equivocal",
        ]
    ] = Field(None, description="Normalized result status")
    evidence_text: str = Field(
        ..., description="Extract of exact text serving as evidence for this finding"
    )
    # Asked for since prompt v4; optional so earlier prompts still validate
    confidence: Optional[float] = Field(
        None, description="How definitely the text states the result (0.0-1.0)"
    )
    # Asked for since prompt v5: notes that the result is not 100% (vocabulary of label/result-mapping.csv)
    qualifiers: List[
        Literal[
            "ほぼ",
            "陽性部分あり",
            "条件付き:細胞",
            "条件付き:低発現",
            "条件付き:%",
            "条件付き:可能性",
            "条件付き:症例",
        ]
    ] = Field(default_factory=list, description="Conditions or notes on the result")
    qualifier_note: Optional[str] = Field(
        None, description="What the qualifiers refer to, e.g., stromal cells, 40-80%"
    )
    applies_to: List[str] = Field(
        ...,
        description="Diagnosis names this finding applies to; empty means all diagnoses in the text",
    )


class ExtractionResult(BaseModel):
    # One input text can cover several diagnoses (one per ICD-O coding line) or none (introductions)
    diagnoses: List[Diagnoses]
    findings: List[Finding]


def get_open_api_schema(model_class) -> dict:
    """Convert a Pydantic model to a raw OpenAPI-compatible schema dict resolving local references ($defs) and nullable types."""
    schema = model_class.model_json_schema()
    defs = schema.pop("$defs", {})

    def clean_schema(node):
        if isinstance(node, dict):
            # 1. Resolve refs first
            if "$ref" in node:
                ref_path = node["$ref"]
                ref_key = ref_path.split("/")[-1]
                if ref_key in defs:
                    resolved = defs[ref_key].copy()
                    return clean_schema(resolved)

            # 2. Convert anyOf containing null type to nullable field
            if "anyOf" in node:
                any_of = node["anyOf"]
                # Look for a null type in anyOf
                null_indices = [
                    i
                    for i, item in enumerate(any_of)
                    if isinstance(item, dict) and item.get("type") == "null"
                ]
                if len(null_indices) == 1 and len(any_of) == 2:
                    null_idx = null_indices[0]
                    other_idx = 1 - null_idx
                    other_item = any_of[other_idx]

                    cleaned_other = clean_schema(other_item)
                    if isinstance(cleaned_other, dict):
                        merged = cleaned_other.copy()
                        merged["nullable"] = True
                        return merged

            # 3. Recursively process all properties
            return {k: clean_schema(v) for k, v in node.items()}

        elif isinstance(node, list):
            return [clean_schema(item) for item in node]
        return node

    return clean_schema(schema)


# A generator takes (prompt, model_name, seed) and returns (raw JSON text, token usage, model version)


def vertex_generator(timeout: float):
    """Gemini on Vertex AI (needs GCP_PROJECT and GCP_LOCATION)."""
    try:
        from google import genai
        from google.genai import types
    except ImportError:
        sys.exit("Error: google-genai is not installed. Please run pip install -r requirements.txt inside .venv first.")

    gcp_project = os.environ.get("GCP_PROJECT")
    gcp_location = os.environ.get("GCP_LOCATION")
    if not gcp_project or not gcp_location:
        sys.exit(
            "Error: GCP_PROJECT and GCP_LOCATION must be set as environment variables or in annotator/.env\n"
            "Please check your .env configuration."
        )

    client = genai.Client(
        vertexai=True,
        project=gcp_project,
        location=gcp_location,
        http_options=types.HttpOptions(
            timeout=int(timeout * 1000),
            retry_options=types.HttpRetryOptions(
                attempts=API_ATTEMPTS,
                initial_delay=10,
                max_delay=120,
                http_status_codes=RETRY_STATUS_CODES,
            ),
        ),
    )
    schema = get_open_api_schema(ExtractionResult)

    def generate(prompt: str, model_name: str, seed: int):
        response = client.models.generate_content(
            model=model_name,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=schema,
                temperature=TEMPERATURE,
                seed=seed,
            ),
        )
        if not response.text:
            raise ValueError("Empty response received from Vertex AI API.")
        meta = response.usage_metadata
        usage = {
            "prompt_tokens": getattr(meta, "prompt_token_count", 0) or 0,
            "output_tokens": getattr(meta, "candidates_token_count", 0) or 0,
            "thinking_tokens": getattr(meta, "thoughts_token_count", 0) or 0,
            "total_tokens": getattr(meta, "total_token_count", 0) or 0,
        }
        # The exact model version that answered, to tell runs of a moving alias apart
        return response.text, usage, response.model_version

    return generate


def openai_generator(base_url: str, timeout: float, max_tokens: int):
    """An OpenAI-compatible chat completions API (vLLM, Ollama). The JSON schema is enforced by the server."""
    import httpx

    headers = {}
    if os.environ.get("OPENAI_API_KEY"):
        headers["Authorization"] = f"Bearer {os.environ['OPENAI_API_KEY']}"
    client = httpx.Client(base_url=base_url, timeout=timeout, headers=headers)
    response_format = {
        "type": "json_schema",
        "json_schema": {"name": "extraction_result", "schema": ExtractionResult.model_json_schema()},
    }

    def generate(prompt: str, model_name: str, seed: int):
        r = client.post(
            "/chat/completions",
            json={
                "model": model_name,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": TEMPERATURE,
                "seed": seed,
                "max_tokens": max_tokens,
                "response_format": response_format,
            },
        )
        r.raise_for_status()
        data = r.json()
        choice = data["choices"][0]
        if choice.get("finish_reason") == "length":
            raise OutputTruncated(
                f"Output was cut off at {max_tokens} tokens (the model is likely repeating itself).",
                choice["message"].get("content") or "",
            )
        raw_output = choice["message"].get("content")
        if not raw_output:
            raise ValueError("Empty response received from the OpenAI-compatible API.")
        # A small model can still produce JSON that breaks the schema; fail here so the file is retried
        ExtractionResult.model_validate_json(raw_output)
        u = data.get("usage") or {}
        # completion_tokens includes reasoning; split it like Gemini's output/thinking counts
        thinking = (u.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0
        usage = {
            "prompt_tokens": u.get("prompt_tokens", 0),
            "output_tokens": u.get("completion_tokens", 0) - thinking,
            "thinking_tokens": thinking,
            "total_tokens": u.get("total_tokens", 0),
        }
        return raw_output, usage, data.get("model")

    return generate


def run_extraction(
    generate,
    prompt_path: Path,
    input_path: Path,
    output_path: Path,
    model_name: str,
    prompt_version: str,
    seed: int,
):
    # Read prompt template and replace placeholder
    with open(prompt_path, "r", encoding="utf-8") as f:
        prompt_tmpl = f.read()

    with open(input_path, "r", encoding="utf-8") as f:
        input_text = f.read()

    prompt = prompt_tmpl.replace("{{INPUT_TEXT}}", input_text)

    print(f"Calling model '{model_name}' on '{input_path.name}'...")

    try:
        raw_output, usage, model_version = generate(prompt, model_name, seed)

        # Parse output to ensure it matches the schema and is valid JSON
        result_json = json.loads(raw_output)
        print(
            f"Token usage: prompt={usage['prompt_tokens']} output={usage['output_tokens']} "
            f"thinking={usage['thinking_tokens']} total={usage['total_tokens']}"
        )

        # Add run metadata (evaluate.py finds the input text via ocr_sources.source_name)
        result_json = {
            "ocr_sources": {"source_name": input_path.name},
            "extraction_runs": {
                "model_name": model_name,
                "model_version": model_version,
                "prompt_version": prompt_version,
                "temperature": TEMPERATURE,
                "seed": seed,
                "status": "success",
                "token_usage": usage,
            },
            **result_json,
        }

        # Write clean formatted JSON
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(result_json, f, indent=2, ensure_ascii=False)

        # A partial output left by an earlier cut-off attempt no longer applies
        output_path.with_name(f"{output_path.stem}.truncated.txt").unlink(missing_ok=True)

        print(f"Successfully processed: {input_path.name} -> {output_path}")
        return usage

    except OutputTruncated as e:
        # Keep the partial output next to the JSONs; the .txt suffix keeps it out of evaluate.py and --resume
        partial_path = output_path.with_name(f"{output_path.stem}.truncated.txt")
        partial_path.parent.mkdir(parents=True, exist_ok=True)
        partial_path.write_text(e.partial_output, encoding="utf-8")
        print(f"Error extracting from {input_path.name}: {e} Partial output: {partial_path}", file=sys.stderr)
        raise
    except Exception as e:
        import traceback

        traceback.print_exc()
        print(f"Error extracting from {input_path.name}: {e}", file=sys.stderr)
        return None


def main():
    parser = argparse.ArgumentParser(
        description="Batch extract information from medical texts using Vertex AI (Gemini) "
        "or an OpenAI-compatible server (e.g. Gemma on vLLM)"
    )
    parser.add_argument(
        "--backend",
        choices=["vertex", "openai"],
        default="vertex",
        help="vertex: Gemini on Vertex AI (default). openai: an OpenAI-compatible API at "
        f"$OPENAI_BASE_URL (default {DEFAULT_OPENAI_BASE_URL}), e.g. vLLM or Ollama",
    )
    parser.add_argument(
        "--model",
        type=str,
        default=None,
        help=f"Model name (default: $ANNOTATOR_GEMINI_MODEL or $GEMINI_MODEL, else {DEFAULT_MODEL}); "
        "required with --backend openai, e.g. google/gemma-4-E4B-it",
    )
    parser.add_argument(
        "--prompt",
        type=str,
        default=str(script_dir / "prompts" / "prompt-v6.2.txt"),
        help="Path to the prompt template text file",
    )
    parser.add_argument(
        "--input-dir",
        type=str,
        default=str(script_dir / "input" / "lung"),
        help="Path to a directory of input .txt files, or a single .txt file "
        "(default: input/lung, the chapter covered by the ground truth)",
    )
    parser.add_argument(
        "--output-dir",
        type=str,
        default=str(script_dir / "output"),
        help="Base directory; each run saves JSONs into a new <timestamp>_<prompt_version> subfolder",
    )
    parser.add_argument(
        "--run-id",
        type=str,
        default=None,
        help="Name of the run subfolder (default: <timestamp>_<prompt_version>); "
        "give the same value to every task of a Cloud Run job so they write into one run",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Skip input files whose JSON already exists in the run folder (to continue a stopped or retried run)",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=DEFAULT_SEED,
        help=f"Generation seed (default: {DEFAULT_SEED}); use different seeds for the runs merged by consensus.py",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"Timeout in seconds for each API request (default: {DEFAULT_TIMEOUT_SECONDS})",
    )
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=DEFAULT_MAX_TOKENS,
        help=f"--backend openai only: cap on output tokens (default: {DEFAULT_MAX_TOKENS}); "
        "a file that reaches it fails at once without retries",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=1,
        help="Number of files sent to the model at the same time (default: 1). "
        "A vLLM server batches them, e.g. 4 on one GPU",
    )
    args = parser.parse_args()

    if args.backend == "openai":
        if not args.model:
            sys.exit("Error: --model is required with --backend openai (e.g. google/gemma-4-E4B-it)")
        model_name = args.model
        generate = openai_generator(
            os.environ.get("OPENAI_BASE_URL", DEFAULT_OPENAI_BASE_URL), args.timeout, args.max_tokens
        )
    else:
        model_name = args.model or os.environ.get(
            "ANNOTATOR_GEMINI_MODEL", os.environ.get("GEMINI_MODEL", DEFAULT_MODEL)
        )
        generate = vertex_generator(args.timeout)

    prompt_path = Path(args.prompt)
    if not prompt_path.exists():
        print(
            f"Error: Prompt template file '{prompt_path}' does not exist.",
            file=sys.stderr,
        )
        sys.exit(1)

    input_path = Path(args.input_dir)
    if not input_path.exists():
        print(f"Error: Input path '{input_path}' does not exist.", file=sys.stderr)
        sys.exit(1)

    # Accept either a single .txt file or a directory of .txt files
    if input_path.is_file():
        txt_files = [input_path]
    else:
        txt_files = sorted(list(input_path.glob("*.txt")))
    if not txt_files:
        print(f"No .txt files found in input path: {input_path}")
        return

    # On Cloud Run Jobs each task takes every <count>-th file; run locally, one task takes them all
    task_index = int(os.environ.get("CLOUD_RUN_TASK_INDEX", 0))
    task_count = int(os.environ.get("CLOUD_RUN_TASK_COUNT", 1))
    if task_count > 1:
        txt_files = txt_files[task_index::task_count]
        print(f"Task {task_index + 1}/{task_count}")

    print(f"Found {len(txt_files)} text files to process.")
    prompt_version = prompt_path.stem

    # Separate each run into its own folder, e.g. output/20261004-195300_prompt-v2/
    run_id = args.run_id or f"{datetime.now():%Y%m%d-%H%M%S}_{prompt_version}"
    output_dir = Path(args.output_dir) / run_id
    print(f"Output folder: {output_dir}")

    totals = {
        "prompt_tokens": 0,
        "output_tokens": 0,
        "thinking_tokens": 0,
        "total_tokens": 0,
    }
    def process(txt_file: Path):
        """Extract one file with retries. Returns (usage or None, reason for a failure)."""
        out_json_file = output_dir / f"{txt_file.stem}.json"
        # Retry errors left after the SDK's own retries (or invalid JSON) before giving up on a file
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                usage = run_extraction(
                    generate,
                    prompt_path,
                    txt_file,
                    out_json_file,
                    model_name,
                    prompt_version,
                    args.seed,
                )
            except OutputTruncated:
                return None, "cut off at the token cap"
            if usage is not None:
                return usage, None
            if attempt < MAX_ATTEMPTS:
                wait = RETRY_WAIT_SECONDS * attempt
                print(f"Retrying {txt_file.name} in {wait}s (attempt {attempt + 1}/{MAX_ATTEMPTS})...")
                time.sleep(wait)
        return None, f"failed {MAX_ATTEMPTS} attempts"

    failed = []
    skipped = 0
    todo = []
    for txt_file in txt_files:
        if args.resume and (output_dir / f"{txt_file.stem}.json").exists():
            print(f"Skipping {txt_file.name} (already extracted)")
            skipped += 1
        else:
            todo.append(txt_file)

    with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
        for txt_file, (usage, reason) in zip(todo, pool.map(process, todo)):
            if usage is None:
                failed.append((txt_file, reason))
                continue
            for k in totals:
                totals[k] += usage[k]

    succeeded = len(txt_files) - len(failed) - skipped
    print(
        f"\nTotal token usage ({succeeded} files): prompt={totals['prompt_tokens']} "
        f"output={totals['output_tokens']} thinking={totals['thinking_tokens']} total={totals['total_tokens']}"
    )

    if failed:
        print(f"\nFailed {len(failed)}/{len(txt_files)} files:", file=sys.stderr)
        for f, reason in failed:
            print(f"  {f} ({reason})", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
