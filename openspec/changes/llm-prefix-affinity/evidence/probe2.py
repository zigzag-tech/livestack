import sys; sys.argv=['x']; exec(open('./probe.py').read())
for h in ("100.64.0.8","100.64.0.27"):
    print("==",h)
    for words in (20,60,100,150,250,400):
        P=text(time.time()+words,2000); a=call(h,P+" "+text(1,words)); b=call(h,P+" "+text(2,words))
        print(f"last {words:3} words differ: second call",b)
