#!/usr/bin/env python3
import argparse, json, sys, time, uuid
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path.home()/"workspace/custom-connectors/custom.bale-bot/bin"))
import bridge_lib as B

def main():
    ap = argparse.ArgumentParser(); sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status"); c = sub.add_parser("claim"); c.add_argument("--limit", type=int, default=10)
    r = sub.add_parser("reply"); r.add_argument("update_id", type=int); r.add_argument("--token", required=True)
    r.add_argument("--chat-id", required=True); r.add_argument("--message-id", type=int)
    h = sub.add_parser("handled"); h.add_argument("update_id", type=int); h.add_argument("--token", required=True)
    a = ap.parse_args(); recs = B.latest()
    if a.cmd == "status":
        counts = {}
        for r_ in recs.values(): counts[r_["status"]] = counts.get(r_["status"],0)+1
        hb = json.loads(B.HEARTBEAT.read_text()) if B.HEARTBEAT.exists() else None
        print(json.dumps({"counts": counts, "heartbeat": hb, "config_owner_ids": B.load_config().get("owner_ids")}, ensure_ascii=False))
    elif a.cmd == "claim":
        out = []
        for r_ in sorted(recs.values(), key=lambda x: x["update_id"]):
            if r_["status"] == "pending" and len(out) < a.limit:
                r_ = dict(r_); r_["status"] = "claimed"; r_["claim_token"] = uuid.uuid4().hex; r_["claimed_at"] = time.time()
                B._fsync_append(B.QUEUE, r_); out.append(r_)
        print(json.dumps(out, ensure_ascii=False))
    elif a.cmd in ("reply", "handled"):
        r_ = recs.get(a.update_id)
        if not r_ or r_.get("claim_token") != a.token or r_["status"] != "claimed":
            print(json.dumps({"ok": False, "error": "not claimed by token"})); return 1
        if a.cmd == "reply":
            from bale import BaleClient
            text = sys.stdin.read()
            cid = int(a.chat_id) if str(a.chat_id).lstrip("-").isdigit() else a.chat_id
            res = BaleClient().send_message(cid, text, a.message_id)
            print(json.dumps({"ok": True, "result": res}, ensure_ascii=False))
        r_ = dict(r_); r_["status"] = "handled"; B._fsync_append(B.QUEUE, r_)
    return 0
if __name__ == "__main__":
    raise SystemExit(main())
