"""Replay the real load of both LLM servers (6 h of llama.cpp timings) and lay Overlord-like conversations over it.
Background calls stay on the server that really served them. Only the conversation calls are placed by the policy."""
import heapq,random,sys
from collections import OrderedDict
D='./'
# measured: prefill ms/token (p50 of calls >200 tokens), decode ms/token, network s from zz-overlord
SRV={8:dict(pre=.76e-3,dec=10.6e-3,net=.004),27:dict(pre=2.23e-3,dec=19e-3,net=.5)}
BG={h:[tuple(map(float,l.split())) for l in open(f'{D}bg{h}.txt')] for h in SRV}
def convs(seed,n):
    r=random.Random(seed); a=max(BG[h][0][0] for h in SRV)+600; b=min(BG[h][-1][0] for h in SRV)-900; out=[]
    for c in range(n):
        t=r.uniform(a,b)
        for k in range(r.randint(3,8)):
            # routing call: 2,250 tokens, 2,119 shared by every such call; answer call: 2,680, 2,200 shared
            out.append((t,f'route',2250,2119,15)); out.append((t,f'answer',2680,2200,90))
            t+=r.uniform(15,90)
    return out
def run(policy,seed,cap,stale=5.0,n=60,primed=False):
    free={h:[0.,0.] for h in SRV}; cache={h:OrderedDict() for h in SRV}; last={}; lat=[];hits=0;waits=[]
    ev=[(t,0,h,d) for h in SRV for t,d,_,_ in BG[h]]+[(c[0],1,i,c) for i,c in enumerate(convs(seed,n))]
    ev.sort(key=lambda e:(e[0],e[1],str(e[2]))); hist={h:[] for h in SRV}; turn={}
    def put(h,key):
        cache[h].pop(key,None); cache[h][key]=1
        while len(cache[h])>cap[h]: cache[h].popitem(last=False)
    def take(h,t,d):
        i=min(range(2),key=lambda i:free[h][i]); s=max(t,free[h][i]); free[h][i]=s+d; return s
    bgid=0
    for t,kind,a,b in ev:
        if kind==0:
            bgid+=1; take(a,t,b); put(a,('bg',bgid)); hist[a].append((t,list(free[a]))); continue
        _,name,ptok,shared,outt=b
        if name=='answer': t=max(t,turn.get(a-1,t))     # the answer call follows the routing call
        def view(h):                                     # what the router knows: the server's queue, `stale` s old
            v=[0,0]
            for tt,f in reversed(hist[h]):
                if tt<=t-stale: v=f; break
            return max(0,min(v)-t)
        reusable=lambda h: name in cache[h] and (name=='route' or primed)   # an answer prompt changes >132 tokens before its end
        def full(h):                                     # both slots busy in the router's view
            v=[0,0]
            for tt,f in reversed(hist[h]):
                if tt<=t-stale: v=f; break
            return min(v)>t-stale and min(v)>t
        def cost(h,know_cache):
            c=SRV[h]; hit=shared if know_cache and reusable(h) else 0
            return c['net']+view(h)+(ptok-hit)*c['pre']+outt*c['dec']
        if policy=='today': h=8 if not full(8) else min(SRV,key=lambda h:view(h)+512*SRV[h]['dec'])
        elif policy=='sticky': h=last.get(name) if last.get(name) else 8
        elif policy=='load-only': h=min(SRV,key=lambda h:cost(h,False))
        elif policy=='cache-first':
            w=[h for h in SRV if name in cache[h]]; h=w[0] if len(w)==1 else 8
        elif policy=='cost': h=min(SRV,key=lambda h:cost(h,True))
        c=SRV[h]; hit=shared if reusable(h) else 0; hits+=hit>0
        d=(ptok-hit)*c['pre']+outt*c['dec']; s=take(h,t,d); put(h,name); last[name]=h; hist[h].append((t,list(free[h])))
        done=s+d+c['net']; turn[a]=done; lat.append(done-t); waits.append(s-t)
    lat.sort(); q=lambda p:lat[int(len(lat)*p)]
    return hits/len(lat),q(.5),q(.95),q(.99),lat[-1]
def table(title,cap,primed):
    print(f'\n{title}\n{"policy":12} {"reuse":>5} {"p50":>6} {"p95":>6} {"p99":>6} {"worst":>6}  (seconds per model call)')
    for p in ('today','sticky','cost'):
        R=[run(p,s,cap,primed=primed) for s in range(12)]; m=lambda i:sum(r[i] for r in R)/len(R)
        print(f'{p:12} {m(0):5.0%} {m(1):6.2f} {m(2):6.2f} {m(3):6.2f} {max(r[4] for r in R):6.1f}')
C={8:27,27:27}
base=list(BG[8])
for k in (1,4,6):
    BG[8]=sorted((t+7.3*j,d,a,b) for j in range(k) for t,d,a,b in base)
    for primed in (False,True): table(f'zz-leaky load x{k}, '+('prefix primed' if primed else 'prompts as they are'),C,primed)
