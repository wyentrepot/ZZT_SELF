#!/usr/bin/env python3
"""单抄一次并打印结果行（证据用）：POST /api/simcon/batch_read mode=single。"""
import json, sys, time, urllib.request, os

WB = "http://127.0.0.1:8790"
TOK = open(os.path.expanduser("~/.cache/wb/ai_token")).read().strip()
METER = sys.argv[1] if len(sys.argv) > 1 else "123456789012"
ITEM = sys.argv[2] if len(sys.argv) > 2 else "02010100"


def req(path, payload=None, method=None, timeout=40):
    data = json.dumps(payload).encode() if payload is not None else None
    r = urllib.request.Request(WB + path, data=data,
                               method=method or ("POST" if data else "GET"),
                               headers={"Authorization": "Bearer " + TOK,
                                        "Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(r, timeout=timeout))


submitted = time.strftime("%Y-%m-%dT%H:%M:%S")
job = req("/api/simcon/batch_read",
          {"meters": [METER], "max_concurrent": 1, "mode": "single", "item": ITEM})
jid = job.get("job_id") or (job.get("job") or {}).get("job_id")
print(f"submit={submitted} job_id={jid}")
deadline = time.time() + 90
while time.time() < deadline:
    snap = req(f"/api/simcon/batch_read/{jid}")
    rows = snap.get("rows") or []
    if rows and snap.get("finished"):
        print(json.dumps({"submitted": submitted, "job_id": jid,
                          "snapshot": {k: snap.get(k) for k in
                                       ("mode", "afn_fn", "item", "addr_mode",
                                        "done", "success", "failed",
                                        "deny_breakdown", "finished")},
                          "row": rows[0]}, ensure_ascii=False, indent=1))
        sys.exit(0)
    time.sleep(1)
print("timeout waiting job")
sys.exit(2)
