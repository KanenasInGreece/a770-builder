#!/usr/bin/env bash
# bench_model.sh — start one GGUF on the A770 (llama.cpp Vulkan) and measure it. TESTING ONLY.
#   bash $A770B_DATA/A770_Builder/harness/bench_model.sh <label> <gguf> <ctx> [extra llama-server args…]
# Leaves the server RUNNING (for the build task) and writes $A770B_DATA/results/<label>.json with:
#   load_s, vram_gib, quality (3 greedy answers), ttft_short_ms / tpot_ms / decode_tps (short prompt),
#   ttft_long_ms at ~N tokens of repo text (long-context prefill), toolcall_ms (round trip incl. parse).
. "$(dirname "$0")/env.sh"; . "$(dirname "$0")/guard.sh"
set -euo pipefail
# env.sh restores an exported A770B_REPLACE. A direct bench has no --replace
# flag. local-build.sh sets the flag on its own bench command. No caller of
# this script needs an inherited value (run_one.sh drops it too).
unset A770B_REPLACE
check_limit_vars A770B_HEALTH_TRIES A770B_BENCH_MAX_TIME || exit 2
LABEL="${1:?label}"; GGUF="${2:?gguf}"; CTX="${3:?ctx}"; shift 3 || shift $#
OUT="$A770B_DATA/results/$LABEL.json"; LOG="$A770B_DATA/logs/llamacpp-a770.log"
mkdir -p "$A770B_DATA/results"
# This script stops before it starts, so the fence has to run before that stop.
# The card lock makes the read and the stop one decision.
card_lock
switch_fence "${A770B_LIVE_PROFILE:-${PROFILE:-}}" "$GGUF" || exit $?
bash "$A770B_SERVE_SCRIPT" stop >/dev/null 2>&1 || true
t0=$(date +%s.%N)
bash "$A770B_SERVE_SCRIPT" start "$GGUF" "$CTX" "$@" | tail -1
# Wait while the server lives. A770B_HEALTH_TRIES bounds the polls only when the caller sets it.
tries=0
until curl -sf --max-time 2 $A770B_HOST:$A770B_PORT/health 2>/dev/null | grep -q '"ok"'; do
  kill -0 "$(cat "$A770B_DATA/logs/llamacpp-a770.pid")" 2>/dev/null || { echo "SERVER DIED"; tail -8 "$LOG" | cut -c1-200; exit 1; }
  tries=$((tries + 1))
  if [ -n "${A770B_HEALTH_TRIES:-}" ] && [ "$tries" -ge "$A770B_HEALTH_TRIES" ]; then break; fi
  sleep "${A770B_HEALTH_PAUSE:-2}"
done
curl -sf $A770B_HOST:$A770B_PORT/health >/dev/null || { echo "not ready"; exit 1; }
load_s=$(echo "$(date +%s.%N) - $t0" | bc)
vram_source=""
if vram=$(gpu_used_gib tagged 2>/dev/null); then
  case "$vram" in *" "*) vram_source=${vram% *}; vram=${vram##* } ;; esac
elif [ "${A770B_ALLOW_NO_NVTOP:-0}" = 1 ]; then
  vram=""
  echo "⚠ VRAM after load: unavailable (A770B_ALLOW_NO_NVTOP=1)" >&2
else
  echo "⛔ VRAM telemetry unavailable after load (nvtop absent or card '$A770B_GPU_MATCH' missing/ambiguous); set A770B_ALLOW_NO_NVTOP=1 only on a headless/unmetered card" >&2
  exit 3
fi
A770B_KEY=$(a770b_api_key); export LABEL GGUF CTX load_s vram vram_source OUT A770B_KEY
echo "summary corpus: $A770B_SUMMARY_CORPUS (the seat's own source — this rung is judged, never the kit's generated corpus)"
python3 - "$A770B_SUMMARY_CORPUS" <<'PY'
import json,os,sys,time,urllib.request,subprocess,glob
U=f"http://{os.environ['A770B_HOST']}:{os.environ['A770B_PORT']}"
# no time limit on a reply unless the caller sets A770B_BENCH_MAX_TIME (seconds)
LIMIT=float(os.environ.get('A770B_BENCH_MAX_TIME') or 0) or None
def post(path,body):
    req=urllib.request.Request(U+path,data=json.dumps(body).encode(),headers={'Content-Type':'application/json','Authorization':'Bearer '+os.environ['A770B_KEY']})
    t=time.time(); d=json.load(urllib.request.urlopen(req,timeout=LIMIT)); return d,(time.time()-t)*1000
def chat(msgs,max_tokens=64,**kw):
    b={"model":"local-builder","messages":msgs,"temperature":0,"max_tokens":max_tokens}; b.update(kw); return post('/v1/chat/completions',b)
vram_raw = os.environ.get('vram', '')
vram_load = float(vram_raw) if vram_raw else None
r={"label":os.environ['LABEL'],"gguf":os.environ['GGUF'],"ctx":int(os.environ['CTX']),"load_s":round(float(os.environ['load_s']),1),"vram_gib_after_load":vram_load,"ts":time.strftime('%Y-%m-%dT%H:%M:%S')}
if os.environ.get("vram_source"):
    r["vram_source"] = os.environ["vram_source"]
q=[]
# max_tokens 256 (was 48), 4096 when REASONING=on: reasoning models (gpt-oss harmony, or this server's own --reasoning on)
# spend their budget in reasoning_content before the answer; the gate reads the CONTENT field only — a builder must deliver in content.
GATE_MAX_TOKENS=4096 if os.environ.get("REASONING","off")=="on" else 256
for p,exp in [("What is 2+2? Answer with the number only.","4"),("What is the capital of Greece? One word.","Athens"),("Write a Python one-liner that prints hello world. Code only.","print(")]:
    d,ms=chat([{"role":"user","content":p}],max_tokens=GATE_MAX_TOKENS)
    m=d['choices'][0]['message']; c=(m.get('content') or '').strip(); rc=m.get('reasoning_content') or ''
    bmsg=os.environ.get('A770B_BUDGET_MESSAGE') or ''
    q.append({"prompt":p,"answer":c[:120],"ok":exp.lower() in c.lower(),"ms":round(ms),
              "reasoning_chars":len(rc),
              "reasoning_truncated":bool(bmsg) and (bmsg in rc),
              "reasoning_tail":rc[-120:]})
r["quality"]=q; r["quality_ok"]=all(x['ok'] for x in q)
d,ms=chat([{"role":"user","content":"Write a 200-word paragraph about git worktrees."}],max_tokens=GATE_MAX_TOKENS)
t=d.get('timings',{}); r["short"]={"prompt_tokens":t.get('prompt_n'),"ttft_ms":round(t.get('prompt_ms',0)),"gen_tokens":t.get('predicted_n'),"tpot_ms":round(t.get('predicted_per_token_ms',0),2),"decode_tps":round(t.get('predicted_per_second',0),1),"wall_ms":round(ms)}
files=sorted(glob.glob(os.path.expanduser(sys.argv[1]),recursive=True))
text=""
for f in files:
    text+=f"\n\n### FILE {os.path.basename(f)}\n"+open(f,errors='ignore').read()
    if len(text)>40000: break   # ≈32k tokens; a 74k-token prefill on the display card reset the Xe engine (2026-09-06 21:05)
d,ms=chat([{"role":"user","content":"Here is source code from a project:\n"+text+"\n\nIn ONE sentence, what does this project do?"}],max_tokens=GATE_MAX_TOKENS)
t=d.get('timings',{}); r["long"]={"prompt_tokens":t.get('prompt_n'),"ttft_ms":round(t.get('prompt_ms',0)),"prefill_tps":round(t.get('prompt_per_second',0),1),"tpot_ms_after_long":round(t.get('predicted_per_token_ms',0),2),"answer":(d['choices'][0]['message'].get('content') or '')[:160],"wall_ms":round(ms)}
tools=[{"type":"function","function":{"name":"read_file","description":"Read a file from the repository","parameters":{"type":"object","properties":{"path":{"type":"string"}},"required":["path"]}}}]
d,ms=chat([{"role":"user","content":"Read the file README.md using the tool."}],max_tokens=96,tools=tools,tool_choice="auto")
m=d['choices'][0]['message']; r["toolcall"]={"ms":round(ms),"parsed":bool(m.get('tool_calls')),"call":json.dumps(m.get('tool_calls'))[:200],"gen_tokens":d.get('timings',{}).get('predicted_n')}
try:
    raw_vram_after = subprocess.check_output(['bash','-c',f". \"{os.environ['A770B_PROJECT']}/harness/env.sh\" >/dev/null 2>&1; . \"{os.environ['A770B_PROJECT']}/harness/guard.sh\"; gpu_used_gib tagged"]).decode().strip()
    *source_after, figure = raw_vram_after.split()
    r["vram_gib_after_probes"] = float(figure)
    if source_after:
        r["vram_source_after_probes"] = source_after[0]
except (subprocess.CalledProcessError, ValueError):
    if os.environ.get("A770B_ALLOW_NO_NVTOP") == "1":
        r["vram_gib_after_probes"] = None
    else:
        print("⛔ VRAM telemetry unavailable after probes; set A770B_ALLOW_NO_NVTOP=1 only on a headless/unmetered card", file=sys.stderr)
        sys.exit(3)
r["kernel_resets"]=int(subprocess.check_output(['bash','-c',f". \"{os.environ['A770B_PROJECT']}/harness/env.sh\" >/dev/null 2>&1; . \"{os.environ['A770B_PROJECT']}/harness/guard.sh\"; kernel_resets_since \"@$(stat -c %Y $A770B_DATA/logs/llamacpp-a770.pid)\""]).decode().strip() or 0)
json.dump(r,open(os.environ['OUT'],'w'),indent=1)
print(json.dumps({k:r[k] for k in ['label','load_s','vram_gib_after_load','quality_ok','short','long','toolcall','vram_gib_after_probes','kernel_resets']})[:1500])
PY
