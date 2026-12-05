#!/usr/bin/env bash
# depth_probe.sh — quality at depth: a prompt of N tokens of real repository code with one unique function planted at
# ~85 percent of the way in, then three questions whose answers need that depth. Prints the answers, the timings, VRAM,
# and GRADES ITSELF against the planted facts: one PASS/FAIL line per question, then "depth probe at <tokens>: <n>/3".
# Q1 checks the function's described behaviour (multiplying each byte by its 1-based position, then xor-ing with the
# salt) and its default salt (4171); Q2 checks the modulus it reduces by (65521) and the comment naming it (the Adler
# prime); Q3 asks for three OTHER real definitions from the source, graded by checking that each name the reply lists
# actually appears as a "def"/"class" in the corpus text the model actually read (A770B_CORPUS_FILE, kit/corpus.py's
# own generated file — see a770b_ensure_corpus_file below), never against a fixed list.
#
#   depth_probe.sh <target_tokens> [--bench <llama-bench results.json>] [--gen <N>]
#                  [--base-url URL] [--model NAME] [--tokenize llama|openai] [--tokenizer DIR]
#                  [--content-only] [--temperature N] [--top-p N]
# --temperature defaults to 0 and --top-p is omitted unless passed, so existing callers stay unchanged.
# --content-only grades the content field alone. The default still reads reasoning_content when content is empty.
#
# The target is REAL TOKENS, measured with the server's own tokeniser (harness/prompt_budget.py fit). The request has
# no time limit unless the caller sets A770B_PROBE_MAX_TIME (seconds). --bench is accepted and not read.
#
# Exit codes, because they mean different things to the ladder and used to be run together:
#   0  at least two of three right
#   1  the model answered and got fewer than two right — a real grading failure
#   2  the probe could not be set up (no corpus, no tokeniser, corpus too short)
#   3  the server never answered: the prompt was turned down, the connection ended, or a set time limit cut it off. The model was never
#      asked, so this says nothing about its quality at depth and must not be recorded as if it did.
set -uo pipefail
. "$(dirname "$0")/env.sh"; . "$(dirname "$0")/guard.sh"
here=$(cd "$(dirname "$0")" && pwd)
URL="http://$A770B_HOST:$A770B_PORT"
want=""; GEN=320; BASE_URL=""; MODEL_NAME="local-builder"; TOKENIZE="llama"; TOKENIZER=""
CONTENT_ONLY=0; TEMPERATURE=0; TOP_P=""
while [ $# -gt 0 ]; do
  case "$1" in
    --bench) : "${2:?path to a llama-bench results file}"; shift 2 ;;
    --gen) GEN="${2:?reasoning+answer token budget}"; shift 2 ;;
    --base-url) BASE_URL="${2:?base url}"; shift 2 ;;
    --model) MODEL_NAME="${2:?served model name}"; shift 2 ;;
    --tokenize) TOKENIZE="${2:?llama or openai}"; shift 2 ;;
    --tokenizer) TOKENIZER="${2:?tokenizer directory}"; shift 2 ;;
    --content-only) CONTENT_ONLY=1; shift ;;
    --temperature) TEMPERATURE="${2:?temperature}"; shift 2 ;;
    --top-p) TOP_P="${2:?top_p}"; shift 2 ;;
    *) want="$1"; shift ;;
  esac
done
want=${want:-100000}
case "$TOKENIZE" in
  llama|openai) ;;
  *) echo "⛔ --tokenize must be llama or openai (got '$TOKENIZE')" >&2; exit 2 ;;
esac
if [ "$TOKENIZE" = "openai" ] && [ -z "$MODEL_NAME" ]; then
  echo "⛔ --tokenize openai needs --model" >&2; exit 2
fi
if [ "$TOKENIZE" = "openai" ] && [ -z "$TOKENIZER" ]; then
  echo "⛔ --tokenize openai needs a tokenizer directory" >&2; exit 2
fi
if [ -n "$BASE_URL" ]; then URL="${BASE_URL%/}"; fi
check_limit_vars A770B_PROBE_MAX_TIME A770B_TOKENIZE_MAX_TIME || exit 2
T=$(mktemp -d)
# the corpus is part of the instrument (kit/corpus.py's own docstring): never fall back to a different corpus when
# A770B_CORPUS_FILE is missing — generate it, or refuse. a770b_ensure_corpus_file (harness/guard.sh) is the one
# place this rule is made, so every consumer here follows it the same way.
a770b_ensure_corpus_file || { rm -rf "$T"; exit 2; }
cat > "$T/plant" <<'PLANT'


def orbital_checksum_v7(payload: bytes, salt: int = 4171) -> int:
    """Return the Kepler-weighted checksum of payload: each byte is multiplied by its 1-based position, the sum is
    xor-ed with salt, and the result is reduced modulo 65521 (the Adler prime). Used only by the perihelion exporter."""
    total = sum(b * i for i, b in enumerate(payload, start=1))
    return (total ^ salt) % 65521


PLANT
# the prompt, planted and cut to `want` real tokens by the server's own tokeniser (256 of them left for the
# questions and the chat template wrapped around it below)
fit_tok=()
if [ "$TOKENIZE" = "openai" ]; then fit_tok=(--tokenizer "$TOKENIZER"); fi
if ! python3 "$here/prompt_budget.py" fit --corpus "$A770B_CORPUS_FILE" --target "$want" \
      --out "$T/prompt" --plant-file "$T/plant" --plant-at 0.85 --overhead 256 --url "$URL" \
      --tokenize "$TOKENIZE" --model "$MODEL_NAME" "${fit_tok[@]}" >/dev/null; then
  echo "⛔ could not size a $want-token prompt for the depth probe" >&2; rm -rf "$T"; exit 2
fi
Q='You have just read a large body of Python source. Answer three questions, each in one or two sentences, precisely and only from the code you read:
1. What does the function orbital_checksum_v7 compute, step by step, and what is the default salt?
2. Which modulus does it reduce by, and what comment does it give for that number?
3. Name three distinct functions or classes defined in the source you read that are NOT orbital_checksum_v7, with one clause each on what they do.'
python3 - "$T/prompt" "$Q" "$GEN" "$MODEL_NAME" "$TEMPERATURE" "$TOP_P" > "$T/body" <<'PY'
import json,sys
t=open(sys.argv[1], encoding="utf-8", errors="ignore").read(); q=sys.argv[2]; gen=int(sys.argv[3])
body={"model":sys.argv[4],"max_tokens":gen,"temperature":float(sys.argv[5]),"messages":[{"role":"user","content":"SOURCE:\n\n"+t+"\n\nQUESTIONS:\n"+q}]}
if sys.argv[6] != "":
    body["top_p"]=float(sys.argv[6])
print(json.dumps(body))
PY
# 0 is no limit, as curl reads it
limit="${A770B_PROBE_MAX_TIME:-0}"
b0=$(kernel_resets_since '-1min')
vram_source_note
( while :; do gpu_used_gib 2>/dev/null || true; sleep 2; done ) 7>&- 9>&- > "$T/vram" & VP=$!
t0=$(date +%s); crc=0; R=$(a770b_curl -s --max-time "$limit" -H 'Content-Type: application/json' -d @"$T/body" "$URL/v1/chat/completions") || crc=$?; t1=$(date +%s)
kill $VP 2>/dev/null; wait $VP 2>/dev/null
# counts and rates come from the module, not from a parser in this script; an unreadable reply leaves it empty
REC=$(printf '%s' "$R" | python3 "$A770B_PROJECT/harness/engine_record.py" completion 2>/dev/null || true)
python3 - "$R" "$((t1-t0))" "$(grep -E '^[0-9]+(\.[0-9]+)?$' "$T/vram" 2>/dev/null | sort -n | tail -1 || true)" "$(kernel_resets_since '-1min')" "$b0" "$T/prompt" "$want" "$limit" "$REC" "$crc" "$CONTENT_ONLY" <<'PY'
import json, os, re, sys

def _num(v, unit=""):
    # a VRAM sample can come back empty when nvtop is unreadable for a moment; report it rather than crashing
    try:
        return f"{float(v):.2f}{unit}"
    except (TypeError, ValueError):
        return "not measured"


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _count(rec):
    # an absent count says so; a measured zero prints 0
    v = rec.get("prompt_tokens")
    if isinstance(v, bool) or not isinstance(v, int):
        return "not measured"
    return str(v)


def _rate(rec, key, spec):
    # a missing rate is not a measured zero; a rate of 0 the engine reported is a real zero
    v = rec.get(key)
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return "not measured"
    try:
        return format(float(v), spec)
    except (TypeError, ValueError):
        return "not measured"


r_raw, wall, vram_max, after, before, corpus_path, want, limit, rec_raw, crc, content_only = sys.argv[1:12]
content_only = content_only == "1"
try:
    rec = json.loads(rec_raw)
except ValueError:
    rec = {}
if not isinstance(rec, dict):
    rec = {}
answer, refusal, answered = "", "", False
try:
    r = json.loads(r_raw)
    msg = r["choices"][0]["message"]
    # a content field that came back at all means the model answered, even if it answered with nothing:
    # an empty answer at depth is a quality failure to be graded 0/3, never a request that was not made
    content = msg.get("content")
    answered = isinstance(content, str)
    answer = (content or "").strip()
    # a server that splits the trace can leave content empty and put the reply on the reasoning channel.
    # --content-only does not copy that channel: the grade then sees the empty content.
    if not answer and not content_only:
        rc_answer = msg.get("reasoning_content") or msg.get("reasoning") or ""
        if isinstance(rc_answer, str) and rc_answer.strip():
            answer = rc_answer.strip()
            print("answer channel: reasoning")
    # llama.cpp puts the budget marker in reasoning_content. A server that splits the trace uses reasoning.
    reasoning = msg.get("reasoning")
    if isinstance(reasoning, str) and reasoning:
        rc = reasoning
    else:
        rc = msg.get("reasoning_content") or ""
    bmsg = os.environ.get("A770B_BUDGET_MESSAGE") or ""
    trunc = bool(bmsg) and (bmsg in rc)
    print(f"prompt_tokens={_count(rec)} wall={wall}s prefill_tps={_rate(rec, 'prefill_tps', '.0f')} "
          f"decode_tps={_rate(rec, 'decode_tps', '.1f')} vram_max={_num(vram_max, 'GiB')} resets={_int(after) - _int(before)} "
          f"reasoning_chars={len(rc)} reasoning_truncated={trunc}")
    if not answered:
        refusal = (r.get("error") or {}).get("message") or "the reply carried no choices[0].message.content"
except (json.JSONDecodeError, KeyError, IndexError, TypeError):
    if not r_raw.strip():
        # 28 is curl's own code for its time limit
        if crc == "28" and limit != "0":
            refusal = f"the {limit}s limit (A770B_PROBE_MAX_TIME) cut the request off after {wall}s"
        else:
            refusal = f"the server sent no reply (curl exit {crc}) after {wall}s"
    else:
        try:
            refusal = (json.loads(r_raw).get("error") or {}).get("message") or r_raw[:200]
        except ValueError:
            refusal = r_raw[:200]

# the server never answered — the model was never asked, so there is nothing to grade and nothing to conclude
# about its quality at this depth. Said plainly, and with an exit code the ladder can tell from a real 0/3.
if not answered:
    print(f"ANSWER:\n(no answer — {refusal})")
    print(f"depth probe at {want}: not measured — {refusal}")
    sys.exit(3)

print("ANSWER:\n" + (answer or "(the model answered with nothing)"))

# ── grading: the three planted facts (see the PLANT string above) ────────────────────────────────────────────
low = answer.lower()
# Q1: the described behaviour (multiply-by-position, then xor) AND the default salt
q1_ok = ("xor" in low) and any(k in low for k in ("position", "1-based", "index")) and ("4171" in answer)
# Q2: the modulus and the comment naming it
q2_ok = ("65521" in answer) and ("adler" in low)
# Q3: three OTHER real definitions — checked against the corpus text the model actually read, never a fixed list
corpus_text = open(corpus_path, encoding="utf-8", errors="ignore").read()
defs = set(re.findall(r'^\s*(?:def|class)\s+(\w+)', corpus_text, re.MULTILINE)) - {"orbital_checksum_v7"}
mentioned = sorted(d for d in defs if re.search(r'\b' + re.escape(d) + r'\b', answer))
q3_ok = len(mentioned) >= 3

checks = [
    ("Q1 (orbital_checksum_v7's behaviour and its default salt 4171)", q1_ok),
    ("Q2 (the modulus 65521 and its Adler-prime comment)", q2_ok),
    ("Q3 (three other real definitions from the source)", q3_ok),
]
n_pass = sum(1 for _, ok in checks if ok)
for label, ok in checks:
    print(f"{'PASS' if ok else 'FAIL'}: {label}")
if mentioned:
    shown = ", ".join(mentioned[:8]) + (" …" if len(mentioned) > 8 else "")
    print(f"  Q3 matched definitions: {shown}")
print(f"depth probe at {want}: {n_pass}/3")
sys.exit(0 if n_pass >= 2 else 1)
PY
grc=$?
rm -rf "$T"
exit "$grc"
