"""Read local Git objects and candidate source files. Report paths and IDs only."""
from pathlib import Path
import subprocess as sp
from release_guard import _SECRET

def audit(root):
    def git(*args):
        return sp.check_output(['git', *args], cwd=root)
    hits = skipped = count = 0
    def inspect(name, data):
        nonlocal hits, count
        count += 1
        if _SECRET.search(data):
            print("REVIEW", name, flush=True)
            hits += 1
    for name in git('ls-files', '-co', '--exclude-standard', '-z').decode().split('\0'):
        path = root / name
        if name and path.is_file():
            if path.stat().st_size > 8000000:
                skipped += 1
            elif path.suffix.lower() not in {'.png','.jpg','.webp','.woff2','.ico','.mp4','.pdf','.zip'}:
                inspect(name, path.read_bytes())
            else:
                skipped += 1
    objects = git('rev-list','--objects','--all')
    rows = sp.run(['git','cat-file','--batch-check=%(objectname) %(objecttype) %(objectsize) %(rest)'],cwd=root,input=objects,stdout=sp.PIPE,check=True).stdout.splitlines()
    with sp.Popen(['git','cat-file','--batch'], cwd=root, stdin=sp.PIPE, stdout=sp.PIPE) as proc:
        for row in rows:
            oid, kind, size, name = row.split(b' ',3)
            if kind != b'blob': continue
            if int(size)>8000000 or name.lower().endswith((b'.png',b'.jpg',b'.webp',b'.woff2',b'.ico',b'.mp4',b'.pdf',b'.zip')):
                skipped += 1
                continue
            proc.stdin.write(oid+b'\n')
            proc.stdin.flush()
            header=proc.stdout.readline().split()
            if header[:3] != [oid,kind,size]: raise RuntimeError('git object mismatch')
            inspect(oid.decode()+' '+name.decode(errors='replace'),proc.stdout.read(int(size)))
            proc.stdout.read(1)
        proc.stdin.close()
        if proc.wait(): raise RuntimeError('git read error')
    print(root, count, hits, skipped, flush=True)
    return hits

if __name__ == '__main__':
    raise SystemExit(bool(sum(audit(r) for r in (Path('.'), Path('vendor/DeepTutor')))))
