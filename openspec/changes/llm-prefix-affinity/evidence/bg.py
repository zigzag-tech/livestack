import subprocess,re
out=subprocess.run("sudo journalctl --since '6 hours ago' --no-pager -o short-unix",shell=True,capture_output=True,text=True,errors="replace").stdout
p=None
for l in out.splitlines():
    if "print_timing" not in l: continue
    ts=float(l.split(None,1)[0])
    m=re.search(r"prompt eval time =\s*([\d.]+) ms /\s*(\d+) tokens",l)
    if m: p=(float(m[1]),int(m[2])); continue
    m=re.search(r" total time =\s*([\d.]+) ms",l)
    if m and p: print(f"{ts-float(m[1])/1000:.3f} {float(m[1])/1000:.3f} {p[0]:.0f} {p[1]}"); p=None
