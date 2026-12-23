"""Exercise public store methods with injected clocks, never system/network devices."""
from datetime import datetime
from grid import U, ORIGIN, MONO
from sdc_mcp_gateway.sdc.state_store import (
    VersionedStateStore, EntityUpdate, ReportFrame, source_epoch, iso,
)

PROVIDER = "virtual"

class Fixture:
    def __init__(self,tau):
        self.wall,self.mono = ORIGIN,MONO
        self.store = VersionedStateStore({PROVIDER:"sim"},stale_after_s=tau,future_tolerance_s=1,
            monotonic_clock=lambda:self.mono,wall_clock=lambda:self.wall)
        self.generation = self.store.begin_session(PROVIDER)

    def at(self,us):
        self.wall,self.mono = ORIGIN+us/U,MONO+us/U

    def frame(self,items,version=1,kind="snapshot"):
        return ReportFrame(PROVIDER,self.generation,"epoch",1,version,kind,
                           tuple(items),self.wall,self.mono)

    def install(self,items):
        assert self.store.install(self.frame(items),{it.handle:0 for it in items})

    def read(self):
        snap, = self.store.snapshots()
        return snap,snap.raw_mdib["stream"]["last_verified_contact_age_ms"]

def metric(stamp,validity="Vld",i=0,version=1):
    h = f"m.{i}"
    src = source_epoch(stamp)
    return EntityUpdate("metric",h,0,version,dict(handle=h,value=72,unit="/min",
        timestamp=iso(src) if src is not None else "unknown",validity=validity),src)

def observe(tau,stamp,arrival,read):
    f = Fixture(tau)
    f.at(arrival)
    f.install([metric(ORIGIN+stamp/U)])
    f.at(read)
    snap,contact = f.read()
    m, = snap.metrics
    stream = m.raw["stream"]
    for field,us in (("source_timestamp",stamp),("received_at",arrival)):
        assert round((datetime.fromisoformat(stream[field]).timestamp()-ORIGIN)*U)==us
    assert snap.provider_status=="connected" and stream["snapshot_complete"]
    return dict(metric=m.freshness,provider=snap.freshness,source_ms=stream["source_age_ms"],
                receipt_ms=stream["receipt_age_ms"],contact_ms=contact,future=stream["future_timestamp"])

def control(row):
    f = Fixture(5)
    wait,mode = row["wait"],row["mode"]
    end = round(wait*U)
    items = [metric(ORIGIN+end/U-age if isinstance(age,(float,int)) else age,valid,i)
             for i,(age,valid,_) in enumerate(row["items"])]
    if mode!="start":
        f.install(items if mode!="other" else [items[0],metric(ORIGIN,"Vld",1,0)])
    f.at(end)
    if mode=="refresh":
        f.install(items)
    if mode=="other":
        result = f.store.apply(f.frame([items[1]],2,"metric"))
        assert result["accepted"]==1 and result["complete"]
    if mode in ("disconnect","incomplete"):
        f.store.invalidate(PROVIDER,"control",disconnected=mode=="disconnect")
    snap,contact = f.read()
    assert snap.provider_status==("disconnected" if mode in ("disconnect","start") else "connected")
    if mode=="start":
        assert contact is None
    else:
        expected = 0 if mode in ("other","refresh") else end
        assert abs(contact*1000-expected)<1
    ages = [m.raw["stream"]["receipt_age_ms"] for m in snap.metrics]
    for i,age in enumerate(ages):
        assert abs(age*1000-(0 if mode=="other" and i==1 else end))<1
    return dict(**row,metric_results=[m.freshness for m in snap.metrics],
                receipt_ms=ages,provider=snap.freshness,contact_ms=contact)
