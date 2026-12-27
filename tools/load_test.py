#!/usr/bin/env python3
"""
Load test of an Ultra SMS Gateway: queues N real SMS through the HTTP API, follows each one until it is
delivered, failed or expired, and reports what the gateway and its phones managed.

Every message is a real SMS, billed by the phone's operator: send them to your own numbers.

    export USG_API_KEY=usg_...          # never on the command line, never printed
    python3 tools/load_test.py --to +243812345678 --count 50
    python3 tools/load_test.py --to +243812345678 --to +243998765432 --count 200 --rate 60 --yes

Standard library only (Python 3.8+). The key is read from USG_API_KEY and appears nowhere in the output or the CSV.
"""
import argparse
import csv
import datetime as dt
import json
import os
import ssl
import statistics
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

FINAL = {"DELIVERED", "FAILED", "EXPIRED"}
# Seconds to wait for delivery reports once every message is at least SENT.
DELIVERY_GRACE = 120


def tls_context():
    """
    The Python of python.org on macOS comes without root certificates until "Install Certificates" is run:
    fall back on the ones of the system, so the gateway's certificate is checked all the same.
    """
    context = ssl.create_default_context()
    paths = ssl.get_default_verify_paths()
    if not (paths.cafile or (paths.openssl_cafile and os.path.exists(paths.openssl_cafile))):
        for bundle in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt"):
            if os.path.exists(bundle):
                context.load_verify_locations(bundle)
                break
    return context


def parse_time(value):
    if not value:
        return None
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


class Api:
    def __init__(self, base_url, key):
        self.base = base_url.rstrip("/")
        self.key = key
        self.tls = tls_context()

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, method=method)
        request.add_header("X-Api-Key", self.key)
        request.add_header("Accept", "application/json")
        request.add_header("User-Agent", "ultra-sms-gateway-load-test")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        started = time.monotonic()
        try:
            with urllib.request.urlopen(request, timeout=30, context=self.tls) as response:
                return response.status, json.loads(response.read() or b"{}"), time.monotonic() - started
        except urllib.error.HTTPError as error:
            try:
                problem = json.loads(error.read() or b"{}")
            except ValueError:
                problem = {}
            return error.code, problem, time.monotonic() - started
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            return 0, {"detail": str(error)}, time.monotonic() - started


def main():
    parser = argparse.ArgumentParser(description="Load test of an Ultra SMS Gateway (real SMS).")
    parser.add_argument("--to", action="append", required=True, help="E.164 number, repeat for several (round robin)")
    parser.add_argument("--count", type=int, default=20, help="messages to queue (default 20)")
    parser.add_argument("--rate", type=float, default=0, help="requests per minute; 0 = as fast as possible (default)")
    parser.add_argument("--threads", type=int, default=4, help="parallel requests when --rate is 0 (default 4)")
    parser.add_argument("--ttl", type=int, default=3600, help="time to live of each message in seconds (default 3600)")
    parser.add_argument("--base-url", default="https://api.ultrasmsgateway.io", help="API address")
    parser.add_argument("--follow", type=int, default=3600, help="seconds to follow the messages after queueing (default 3600)")
    parser.add_argument("--poll", type=int, default=10, help="seconds between two status rounds (default 10)")
    parser.add_argument("--max", type=int, default=500, help="refuse a --count above this, as a safety (default 500)")
    parser.add_argument("--csv", default=None, help="where to write the per message results (default: ./load-test-<run>.csv)")
    parser.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    args = parser.parse_args()

    key = os.environ.get("USG_API_KEY", "").strip()
    if not key:
        sys.exit("Set the API key in USG_API_KEY first (export USG_API_KEY=usg_...).")
    if args.count < 1 or args.count > args.max:
        sys.exit(f"--count must be between 1 and {args.max} (raise --max on purpose to go further).")

    run = dt.datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    print(f"Run {run}: {args.count} real SMS to {', '.join(args.to)} through {args.base_url}")
    if args.rate:
        print(f"Queued at {args.rate:g} per minute, about {args.count / args.rate:.1f} min.")
    if not args.yes and input("Send them? Type yes: ").strip().lower() not in ("yes", "oui"):
        sys.exit("Nothing sent.")

    api = Api(args.base_url, key)
    # One check first: a gateway out of reach, or a refused key, stops the run before any SMS.
    status, doc, _ = api.call("GET", "/v1/messages/00000000-0000-0000-0000-000000000000")
    if status == 0:
        sys.exit(f"The API cannot be reached: {doc.get('detail')}")
    if status in (401, 403):
        sys.exit(f"The API refuses the key (HTTP {status}): {doc.get('detail') or doc.get('title')}")
    rows = []
    lock = threading.Lock()

    def queue(i):
        to = args.to[i % len(args.to)]
        body = {
            "to": to,
            "body": f"Ultra SMS Gateway load test {i + 1}/{args.count} ({run})",
            "ttlSeconds": args.ttl,
            "clientReference": f"load-{run}-{i + 1}",
        }
        status, doc, took = api.call("POST", "/v1/messages", body)
        row = {"n": i + 1, "to": to, "http": status, "submitSeconds": round(took, 3), "id": doc.get("id"),
               "status": doc.get("status") if status in (200, 202) else "REJECTED",
               "failureReason": doc.get("failureReason") or (None if status in (200, 202) else (doc.get("detail") or doc.get("title"))),
               "createdAt": doc.get("createdAt"), "sentAt": None, "deliveredAt": None}
        with lock:
            rows.append(row)
            done = len(rows)
        print(f"\r  queued {done}/{args.count}  last: HTTP {status} in {took * 1000:.0f} ms   ", end="", flush=True)

    started = time.monotonic()
    if args.rate:
        gap = 60.0 / args.rate
        for i in range(args.count):
            queue(i)
            time.sleep(max(0.0, started + (i + 1) * gap - time.monotonic()))
    else:
        with ThreadPoolExecutor(max_workers=max(1, args.threads)) as pool:
            list(pool.map(queue, range(args.count)))
    queue_seconds = time.monotonic() - started
    print()

    accepted = [r for r in rows if r["id"]]
    codes = {}
    for r in rows:
        codes[r["http"]] = codes.get(r["http"], 0) + 1
    print(f"Queueing: {len(accepted)}/{args.count} accepted in {queue_seconds:.1f} s "
          f"({len(accepted) / queue_seconds * 60:.0f} per minute). HTTP codes: {codes}")
    latencies = sorted(r["submitSeconds"] for r in rows)
    if latencies:
        print(f"API answer time: median {statistics.median(latencies) * 1000:.0f} ms, "
              f"95 % under {latencies[int(len(latencies) * 0.95) - 1 if len(latencies) > 1 else 0] * 1000:.0f} ms")

    # Follow every accepted message until it is final, or until --follow runs out.
    deadline = time.monotonic() + args.follow
    waiting_reports_since = None
    try:
        while time.monotonic() < deadline:
            open_rows = [r for r in accepted if r["status"] not in FINAL]
            if not open_rows:
                break
            for r in open_rows:
                status, doc, _ = api.call("GET", f"/v1/messages/{r['id']}")
                if status == 200:
                    r.update(status=doc.get("status"), failureReason=doc.get("failureReason"),
                             sentAt=doc.get("sentAt"), deliveredAt=doc.get("deliveredAt"))
            counts = {}
            for r in accepted:
                counts[r["status"]] = counts.get(r["status"], 0) + 1
            elapsed = time.monotonic() - started
            print(f"\r  {elapsed / 60:5.1f} min  " + "  ".join(f"{k} {v}" for k, v in sorted(counts.items())) + "      ",
                  end="", flush=True)
            # SENT may stay so when the operator sends no delivery report: once nothing waits for a phone any more,
            # give the reports DELIVERY_GRACE seconds, then stop.
            if all(r["status"] in FINAL or r["status"] == "SENT" for r in accepted):
                waiting_reports_since = waiting_reports_since or time.monotonic()
                if time.monotonic() - waiting_reports_since > DELIVERY_GRACE:
                    break
            else:
                waiting_reports_since = None
            time.sleep(args.poll)
    except KeyboardInterrupt:
        print("\nStopped following (the messages already queued keep going).")
    print()

    report(rows, accepted)
    path = args.csv or f"load-test-{run}.csv"
    with open(path, "w", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(sorted(rows, key=lambda r: r["n"]))
    print(f"Per message results: {os.path.abspath(path)}")


def report(rows, accepted):
    counts = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    print("Final statuses: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))

    sent = sorted((parse_time(r["sentAt"]), r) for r in accepted if r["sentAt"])
    if len(sent) >= 2:
        span = (sent[-1][0] - sent[0][0]).total_seconds()
        print(f"Sending by the phones: {len(sent)} SMS between the first and the last in {span / 60:.1f} min"
              + (f", that is {(len(sent) - 1) / span * 60:.1f} per minute ({(len(sent) - 1) / span * 3600:.0f} per hour)" if span else ""))
    waits = [(parse_time(r["sentAt"]) - parse_time(r["createdAt"])).total_seconds() for _, r in sent if r["createdAt"]]
    if waits:
        print(f"Wait in the queue before sending: median {statistics.median(waits):.0f} s, longest {max(waits):.0f} s")
    delivered = [r for r in accepted if r["deliveredAt"] and r["sentAt"]]
    if delivered:
        lags = [(parse_time(r["deliveredAt"]) - parse_time(r["sentAt"])).total_seconds() for r in delivered]
        print(f"Delivery after sending: median {statistics.median(lags):.0f} s ({len(delivered)} delivery reports)")
    reasons = {}
    for r in rows:
        if r["status"] in ("FAILED", "EXPIRED", "REJECTED"):
            reasons[r["failureReason"] or r["status"]] = reasons.get(r["failureReason"] or r["status"], 0) + 1
    if reasons:
        print("Failures: " + ", ".join(f"{k} × {v}" for k, v in sorted(reasons.items(), key=lambda kv: -kv[1])))
    stuck = [r for r in accepted if r["status"] not in FINAL and r["status"] != "SENT"]
    if stuck:
        print(f"Still waiting when the follow-up ended: {len(stuck)} (status {stuck[0]['status']} for the first one)")


if __name__ == "__main__":
    main()
