"""Stage embedding cancellation on the pinned pre-holds facade.

Usage: python3 backport-process-node-embedding.py OLD/process_node.py NEW/process_node.py

No edits in place. Only the known source or the exact output of the earlier
holds backport is accepted. Copy sibling packages from OLD without changing them.
"""
import argparse
import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile


ORIGINAL = "fbac0514e0a36419c224e7b2f7d2dea09d630b82e501ef5499c547915b6309a9"
HOLDS = "3ddc3e7a0973e3b6a63100520d532804dd69194e64a94f9d757b14efeef095b4"
HERE = Path(__file__).resolve().parent


def checked_source(path):
    original = path.read_bytes()
    if hashlib.sha256(original).hexdigest() == ORIGINAL:
        with tempfile.TemporaryDirectory() as d:
            copy = Path(d, 'process_node.py')
            copy.write_bytes(original)
            subprocess.run([sys.executable, '-I', HERE / 'backport-process-node-holds.py', copy],
                           check=True, timeout=15)
            original = copy.read_bytes()
    if hashlib.sha256(original).hexdigest() != HOLDS:
        raise ValueError('unexpected process node release or holds backport')
    return original.decode('utf-8')


def build(source):
    current = (HERE.parent / 'livestack_node' / 'process_node.py').read_text(encoding='utf-8')
    methods = current[current.index('    async def _embedding_result('):current.index('    def finish(self, token,')]
    if not all(signature in methods for signature in (
            'async def begin_embedding(', 'async def send_embedding(', 'def embedding_response(')):
        raise ValueError('embedding implementation changed')

    def replace(old, new):
        nonlocal source
        if source.count(old) != 1:
            raise ValueError(f'expected one instance of {old!r}')
        source = source.replace(old, new)

    replace('async def begin(self, unit):', 'async def begin(self, unit, owner=None):')
    replace("""            self.holds[token] = asyncio.current_task()
            self.last_used = time.monotonic()""",
            """            self.holds[token] = owner or asyncio.current_task()
            if owner is None:
                self.last_used = time.monotonic()""")
    replace('    def finish(self, token):',
            methods + '    def finish(self, token, *, abandoned=False):')
    replace('if self.holds.pop(token, None) is not None:',
            'if self.holds.pop(token, None) is not None and not abandoned:')
    replace("""        hold=await node.begin(unit)
        try:
            headers={""",
            """        embedding = request.method == 'POST' and path.rstrip('/') == 'v1/embeddings'
        if embedding:
            hold = await node.begin_embedding(request, unit)
        else:
            hold = await node.begin(unit)
        try:
            headers={""")
    replace("""            response=await node.http.send(req,stream=True)
        except BaseException:
            node.finish(hold);raise""",
            """            if embedding:
                response = await node.send_embedding(request, req)
                return node.embedding_response(hold, response)
            else:
                response = await node.http.send(req, stream=True)
        except BaseException as exc:
            abandoned = embedding and (isinstance(exc, asyncio.CancelledError)
                                       or isinstance(exc, HTTPException) and exc.status_code == 499)
            node.finish(hold, abandoned=abandoned)
            raise""")
    compile(source, 'process_node.py', 'exec')
    return source.encode('utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('target', type=Path)
    args = parser.parse_args()
    output = build(checked_source(args.source))
    with args.target.open('xb') as f:
        f.write(output)
    print(hashlib.sha256(output).hexdigest())


if __name__ == '__main__':
    main()
