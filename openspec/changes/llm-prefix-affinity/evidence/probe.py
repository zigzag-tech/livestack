import json,urllib.request,time,random,sys
def call(h,prompt,n=1,prefill=True):
    ms=[{"role":"user","content":prompt}]+([{"role":"assistant","content":"{"}] if prefill else [])
    b=json.dumps({"model":"require:class=llm","max_tokens":n,"temperature":0,"messages":ms,"chat_template_kwargs":{"enable_thinking":False}}).encode()
    t=time.time(); r=urllib.request.urlopen(urllib.request.Request(f"http://{h}:8188/v1/chat/completions",b,{"content-type":"application/json"}),timeout=90)
    d=json.load(r); tm=d.get("timings",{}); u=d["usage"]
    return f'prompt={u["prompt_tokens"]} cached={u.get("prompt_tokens_details",{}).get("cached_tokens")} computed={tm.get("prompt_n")} prefill_ms={tm.get("prompt_ms",0):.0f} wall={time.time()-t:.2f}s served={r.headers.get("x-harmony-node") or r.headers.get("x-harmony-unit") or ""}'
w="river stone lamp copper window garden letter signal orbit marble cotton engine harbor violin pepper ladder".split()
def text(seed,n): r=random.Random(seed); return " ".join(r.choice(w) for _ in range(n))
for h in sys.argv[1:]:
    print("==",h); P=text(time.time(),2000)
    for tail in ("hi","yes","i don't understand. explain"): print(f"{tail[:12]:13}",call(h,P+"\nMESSAGE: "+tail+"\nOutput JSON only: {\"cards\": [\"Q3\"], \"items\": [\"wi-...\"]}"))
    print("other prompts x3"); [call(h,text(i+time.time(),500)) for i in range(3)]
    print(f"{'after others':13}",call(h,P+"\nMESSAGE: again\nOutput JSON only: {\"cards\": [\"Q3\"], \"items\": [\"wi-...\"]}"))
    print("long tail change (last 400 words differ)"); print(f"{'tail 400':13}",call(h,P+text(5,400))); print(f"{'tail 400 b':13}",call(h,P+text(6,400)))
