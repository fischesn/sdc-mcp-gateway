"""Independent integer-time fixture. No import of gateway code."""
import itertools
import random

U = 1_000_000
SEED = 4786924
ORIGIN = 1767225600
MONO = 10000
TAUS = (1,5,10)
TIMES = (0,1800,3600)
OFFSETS = (0,-500,500,-1000,1000,-2000,2000,-5000,5000)
PPMS = (0,-50,50,-200,200)
DELAYS = (0,100000,1000000,3000000,6000000)

def jitter():
    rng = random.Random(SEED)
    return [round(rng.uniform(0,6)*U) for _ in range(10)]

def inputs(draws):
    assert len(set(draws+list(DELAYS)))==15 and all(0<=j<=6*U for j in draws)
    delays = [("d"+str(i),v) for i,v in enumerate(DELAYS)] + [("j"+str(i),v) for i,v in enumerate(draws)]
    for t,b,p,(level,d),tau in itertools.product(TIMES,OFFSETS,PPMS,delays,TAUS):
        bound = tau*U
        for w in (0,bound-1000,bound,bound+1000):
            generated = t*U
            sent = generated+b*1000+t*p
            arrival = generated+d
            read = arrival+w
            yield dict(t=t,offset_ms=b,ppm=p,level=level,delay_us=d,tau=tau,wait_us=w,
                       stamp_us=sent,arrival_us=arrival,read_us=read)

def boundaries():
    for tau,test,step in itertools.product(TAUS,("future","source","receipt"),(-1000,0,1000)):
        s = (-U if test=="future" else tau*U)+step if test!="receipt" else 0
        r = tau*U+step if test=="receipt" else 0
        expected = "invalid" if test=="future" and step<0 else (
            "stale" if test!="future" and step>0 else "fresh")
        yield dict(tau=tau,test=test,step_us=step,source_us=s,receipt_us=r,expected=expected)

def controls():
    # tau=5 s. Each tuple: source age in s (None/bad -> unknown), validity, expected metric.
    def cell(name,items,device,wait=0,mode="normal"):
        return dict(name=name,items=items,expected_device=device,wait=wait,mode=mode)
    valid = (0,"Vld","fresh")
    old = (7,"Vld","stale")
    invalid = (None,"Vld","invalid")
    yield cell("start",[],"unavailable",mode="start")
    yield cell("empty",[],"fresh")
    yield cell("empty-timeout",[],"stale",6)
    yield cell("disconnected",[(0,"Vld","unavailable")],"unavailable",mode="disconnect")
    yield cell("disconnect-invalid-timeout",[(None,"bad","unavailable")],"unavailable",6,"disconnect")
    yield cell("incomplete",[(0,"Vld","invalid")],"invalid",mode="incomplete")
    yield cell("incomplete-timeout",[(7,"Vld","invalid")],"invalid",6,"incomplete")
    yield cell("no-source",[invalid],"invalid")
    yield cell("malformed-source",[("bad","Vld","invalid")],"invalid")
    yield cell("too-future",[(-2,"Vld","invalid")],"invalid")
    yield cell("bad-quality",[(0,"Inv","invalid")],"invalid")
    yield cell("bad-quality-old-source",[(8,"Inv","invalid")],"invalid")
    yield cell("quality-missing",[(0,None,"fresh")],"fresh")
    yield cell("quality-empty",[(0,"","fresh")],"fresh")
    yield cell("quality-case",[(0,"VaLiD","fresh")],"fresh")
    yield cell("mixed-stale",[valid,old],"stale")
    yield cell("mixed-invalid",[old,invalid,valid],"invalid")
    yield cell("mixed-timeout",[old,invalid],"stale",6)
    yield cell("invalid-contact-boundary",[invalid],"invalid",5)
    yield cell("invalid-contact-expired",[invalid],"stale",5.001)
    yield cell("refresh-unchanged",[(1,"Vld","stale")],"stale",6,"refresh")
    yield cell("refresh-invalid",[invalid],"invalid",6,"refresh")
    yield cell("other-report",[old,valid],"stale",6,"other")
