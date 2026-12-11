"""Does a router that counts its own sends wait less? Re-places one router's real LLM calls with the real ranker.

  cd node-py && HARMONY_DEMAND_LOG_DIR=$(mktemp -d) python ../openspec/changes/llm-prefix-affinity/evidence/replay_own_sends.py DIR T0 [LOAD]

DIR holds leaky.jsonl, whitby.jsonl (the nodes' demand logs), routes.jsonl, placement.jsonl (the router's), any other
router's as routes_*.jsonl (for its calls' token bounds), all from ~/.cache/livestack/demand, and view.json (one GET
/fleet). T0 is the first unix second to replay. LOAD repeats every other caller's call that many times, 7.3 s apart;
otherwise it stays where and when it ran. A moved call is priced from its tokens; a view is as old as the logged ones were."""
import collections, glob, heapq, json, os, random, sys
os.environ['LIVESTACK_NODE_REGION'] = 'cn'
sys.path[:0] = [os.getcwd(), os.getcwd() + '/examples/harmony-llm']
import fleet_route as fr
from own_sends import OwnSends
S, T0, LOAD = sys.argv[1] + '/', float(sys.argv[2]), int((sys.argv + ['1'])[3])
ROUTER = 'router-zz-overlord'
URL = {'leaky': 'http://100.64.0.8:8188', 'whitby': 'http://100.64.0.27:8188'}
# measured seconds: prefill and decode per token, network from the router
PRE = {'leaky': .76e-3, 'whitby': 2.23e-3}; DEC = {'leaky': 11.4e-3, 'whitby': 19e-3}; NET = {'leaky': .004, 'whitby': .5}


def lines(f):
    for l in open(S + f, errors='replace'):
        try: yield json.loads(l)
        except ValueError: pass          # a torn first or last line


stale = sorted(r['ts'] - n['load']['measured_at'] for r in lines('placement.jsonl')
               if r.get('event') == 'decision' and r['ts'] >= T0 for c in r['problem']['candidates']
               for n in [c['facts'].get('fleet.node') or {}]
               if c['facts'].get('fleet.host_id') in ('zz-leaky', 'zz-whitby') and (n.get('load') or {}).get('measured_at'))
at_ = lambda v, p: sorted(v)[int(len(v) * p)]
AGE = at_(stale, .05), at_(stale, .95)
print('age of a load sample when used: p50 %.1f s, p95 %.1f s' % (at_(stale, .5), at_(stale, .95)))
toks = {r['request_id']: (r.get('fleet_route') or {}).get('expected_tokens') for r in lines('routes.jsonl')}
Q = sorted(((r['ts'], s, r) for s in URL for r in lines(s + '.jsonl') if r['ts'] >= T0 and r['outcome'] == 'ok'), key=lambda x: x[0])
bound = {r['request_id']: (r.get('fleet_route') or {}).get('expected_tokens')
         for f in glob.glob(S + 'routes*.jsonl') for r in lines(os.path.basename(f))}
mine = lambda r: r.get('routed_by') == ROUTER and r['request_id'] in toks
Q = sorted(((t + 7.3 * k, s, r) for t, s, r in Q for k in range(1 if mine(r) else LOAD)), key=lambda x: x[0])
view = json.load(open(S + 'view.json')); NOW = view['generated_at']
NODE = {s: next(n for h in view['hosts'].values() for n in h.get('nodes') or [] if n['peer'].startswith(URL[s])) for s in URL}


def show(name, place, waits, lat):
    print(f"{name:10} n {len(lat)} {dict(place)} wait p95 {at_(waits,.95):.1f} p99 {at_(waits,.99):.1f} sum {sum(waits):.0f} "
          f">1s {sum(w > 1 for w in waits)} | latency p50 {at_(lat,.5):.2f} p95 {at_(lat,.95):.2f} p99 {at_(lat,.99):.2f}")


def run(counts, seed):
    rnd = random.Random(seed); clock = [0.]; own = OwnSends(lambda: clock[0]); ends = []
    free = {s: [0., 0.] for s in URL}; jobs = {s: [] for s in URL}; svc_s = {s: 3. for s in URL}
    waits, lat, place = [], [], collections.Counter()
    for t, s0, r in Q:
        while ends and ends[0][0] <= t:
            clock[0], _, row = heapq.heappop(ends); own.end(row)
        clock[0] = t
        s, svc = s0, max(.01, (r['elapsed_ms'] - (r.get('queue_ms') or 0)) / 1000)
        if mine(r):
            for h in URL:                # what the node said when it was last sampled
                n, at, J = NODE[h], t - rnd.uniform(*AGE), jobs[h][-400:]
                left = sorted(max(0, x - at) for a, b, e, x in J if a <= at and b <= at < e)
                queued = [x - b for a, b, e, x in J if a <= at < b]; waiting = len(queued)
                lanes = (left + [0., 0.])[:max(2, len(left))]
                for d in queued: heapq.heapify(lanes); heapq.heapreplace(lanes, lanes[0] + d)
                n['load'].update(in_flight=len(left), measured_at=at)
                n['inventory']['units']['qwen4_35b']['queue'].update(
                    in_flight=len(left), waiting=waiting, estimated_service_s=svc_s[h],
                    estimated_wait_s=min(lanes))
            to, _ = fr.choose(own.correct(view) if counts else view, {'class': 'llm'}, [], 'router://x',
                              now=NOW, expected_tokens=toks[r['request_id']])
            s = next(h for h in URL if URL[h] == to)
            if s != s0: svc = (r['prompt_tokens'] or 0) * PRE[s] + (r['completion_tokens'] or 0) * DEC[s]
        i = free[s].index(min(free[s])); b = max(t, free[s][i]); e = free[s][i] = b + svc
        # a node prices a slot at the answer's token bound, not at its real length
        jobs[s].append((t, b, e, b + (bound[r['request_id']] / 90 if bound.get(r['request_id']) else svc_s[s])))
        svc_s[s] = .8 * svc_s[s] + .2 * svc
        if mine(r):
            heapq.heappush(ends, (e, r['request_id'], own.begin(URL[s], toks[r['request_id']] or 512, 600)))
            waits.append(b - t); lat.append(e - t + NET[s]); place[s] += 1
    show('counting' if counts else 'view only', place, waits, lat)


M = [(s, r) for _, s, r in Q if mine(r)]
show('as it ran', collections.Counter(s for s, _ in M), [(r.get('queue_ms') or 0) / 1e3 for _, r in M], [r['elapsed_ms'] / 1e3 + NET[s] for s, r in M])
for seed in range(3):
    run(False, seed); run(True, seed)
