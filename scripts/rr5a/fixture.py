"""RR5a. Single-provider normalized input, integer virtual milliseconds."""
from pathlib import Path
from datetime import datetime, UTC
import hashlib
import json

KEY = "monitor"
URL = "sdc://devices/monitor/history"
MAPPING = Path("config/informatics-ir2/mapping.json")
BASE = 1795392000
MARKS = {0:"reference1", 20000:"activate", 40000:"escalate", 60000:"reference2", 80000:"clear"}

def sha(f):
    return hashlib.sha256(f.read_bytes()).hexdigest()

def read(f):
    return json.loads(f.read_bytes())

def save(f, obj):
    with f.open("x", encoding="utf8", newline="\n") as fp:
        json.dump(obj, fp, allow_nan=False, sort_keys=True, indent=1)
        fp.write("\n")

def events(per10, shape, episodes):
    step = (10000 if shape=="steady" else 1000)//per10
    assert step*per10==(10000 if shape=="steady" else 1000)
    versions = {"metric":0,"alert":0}
    for i in range(episodes*10*per10):
        ms = 10000*(i//per10) + step*(i%per10)
        label = MARKS.get(ms%100000, "background")
        stamp = BASE + ms/1000
        ts = datetime.fromtimestamp(stamp,UTC).isoformat(timespec="milliseconds")
        if label in ("activate","escalate","clear"):
            kind = "alert"
            active = label!="clear"
            data = dict(handle="alarm",presence=active,kind="Phy",priority="Hi" if label=="escalate" else "Me",
                        lifecycle_state="active" if active else "inactive",source_metric_handles=["hr"],timestamp=ts)
        else:
            kind = "metric"
            data = dict(handle="hr",unit="/min",code="147842",coding_system="urn:oid:1.2.840.10004.1.1.1.0.0.1",
                        unit_coding_system="http://unitsofmeasure.org",validity="Vld",
                        value=105 if label=="reference2" else 100 if label=="reference1" else 101,timestamp=ts)
        versions[kind] += 1
        yield i+1, ms, label, kind, versions[kind], data
