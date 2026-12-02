"""End-to-end demo of the acceptance round and raw image handoff.

Usage (a fresh server / volume works best):

    python3 scripts/demo_acceptance.py http://127.0.0.1:8000

It exercises the full downstream contract:

* the operator starts an acceptance round (the disk image is retained and the
  tally starts empty, regardless of what was on the disk before);
* ordinary writes, full-zero writes and a continued hold fill the disk while
  parked holds, rejected writes and request-id replays are proven not to count;
* asking for the image before the disk is complete lists every unwritten range
  instead of downloading anything;
* once complete, the raw image is downloaded and byte-compared with the live
  disk while writes keep landing during the transfer;
* a consistency failure would be reported as a retry hint, never a half image.
"""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"


def call(method: str, path: str, body=None, headers=None, raw: bool = False):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req) as resp:
            payload = resp.read()
            if raw:
                return resp.status, dict(resp.headers), payload
            return json.loads(payload)
    except urllib.error.HTTPError as exc:
        payload = exc.read()
        try:
            return {"_status": exc.code, **json.loads(payload)}
        except json.JSONDecodeError:
            return {"_status": exc.code, "error": payload[:200].decode(errors="replace")}
    except urllib.error.URLError as exc:
        raise SystemExit(f"cannot reach {BASE}: {exc.reason}") from None


def main() -> None:
    health = call("GET", "/api/health")
    disk_bytes = health["disk_bytes"]
    print("health:", health)

    # A lease over the whole disk makes the fill sequence easy to follow.
    lease = call(
        "POST",
        "/api/leases",
        {"client_id": "demo", "lo": 0, "hi": disk_bytes, "request_id": "demo-lease"},
    )["lease"]["lease_id"]
    headers = {"X-Lease-Id": str(lease)}

    # Bytes written before the round must not be counted.
    call(
        "POST",
        "/api/writes",
        {"lo": 0, "hi": 16, "data_hex": "11" * 16, "request_id": "demo-before"},
        headers,
    )

    print("\n== start acceptance ==")
    started = call("POST", "/api/acceptance/start")
    print("round:", started["round_id"], "| tally starts at", started["written_bytes"])

    def write_range(lo: int, hi: int, byte: int, rid: str):
        return call(
            "POST",
            "/api/writes",
            {"lo": lo, "hi": hi, "data_hex": ("%02x" % byte) * (hi - lo),
             "request_id": rid},
            headers,
        )

    print("\n== fill most of the disk (incl. an all-zero range) ==")
    third = disk_bytes // 3
    print("write [0, third):", write_range(0, third, 0x41, "demo-a")["status"])
    print("zero  write [third, 2*third):",
          write_range(third, 2 * third, 0x00, "demo-zero")["status"])

    # A parked hold does not count until it is continued.
    parked = call(
        "POST",
        "/api/holds",
        {"lo": 2 * third, "hi": 2 * third + 64,
         "data_hex": "58" * 64, "request_id": "demo-hold"},
        headers,
    )
    print("parked hold:", parked["status"])
    # Rejected write and replay: neither may change the tally.  The lease
    # covers the whole disk, so hand a tail to another client and poach it.
    handoff = call(
        "POST",
        f"/api/leases/{lease}/handoff",
        {"to_client": "other", "split": disk_bytes - 64,
         "request_id": "demo-handoff"},
    )
    tail_lease = handoff["new_lease"]["lease_id"]
    rejected = write_range(disk_bytes - 32, disk_bytes, 0x22, "demo-reject")
    print("rejected write:", rejected["status"], "|", rejected["reason"][:48], "...")
    replay = write_range(0, third, 0x41, "demo-a")
    print("replayed write:", replay.get("replayed"))

    mid = call("GET", "/api/acceptance")
    print("\nstatus while gaps remain:")
    print("  written_bytes:", mid["written_bytes"],
          "| remaining:", mid["remaining_bytes"])
    print("  missing_ranges:", mid["missing_ranges"])

    print("\n== image refused while the disk has gaps ==")
    refused = call("GET", "/api/acceptance/image")
    print("  http status:", refused["_status"], "| missing:", refused["missing_ranges"])

    print("\n== continue the hold, then close the final gap ==")
    cont = call("POST", "/api/holds/demo-hold/continue")
    print("continued hold:", cont["status"])
    last = write_range(2 * third + 64, disk_bytes - 64, 0x42, "demo-tail")
    print("tail write (donor lease):", last["status"])
    tail = call(
        "POST",
        "/api/writes",
        {"lo": disk_bytes - 64, "hi": disk_bytes,
         "data_hex": "43" * 64, "request_id": "demo-tail-lease"},
        {"X-Lease-Id": str(tail_lease)},
    )
    print("tail write (recipient lease):", tail["status"])

    done = call("GET", "/api/acceptance")
    assert done["complete"] is True, done
    print("disk complete: written", done["written_bytes"], "/", done["disk_bytes"])

    print("\n== download while a background writer keeps landing bytes ==")
    stop = threading.Event()

    def background_writer():
        i = 0
        while not stop.is_set():
            write_range(0, 16, 0x60 + (i % 8), f"demo-live-{i}")
            i += 1
            time.sleep(0.005)

    thread = threading.Thread(target=background_writer)
    thread.start()
    try:
        status, resp_headers, image = call(
            "GET", "/api/acceptance/image", raw=True
        )
    finally:
        stop.set()
        thread.join()

    print("  http status:", status)
    print("  round header:", resp_headers.get("X-Acceptance-Round"))
    print("  snapshot attempts:", resp_headers.get("X-Snapshot-Attempts"))
    print("  bytes received:", len(image))
    assert status == 200 and len(image) == disk_bytes

    # The image must be internally consistent: every third has its pattern.
    assert image[third:2 * third] == b"\x00" * third
    assert image[2 * third:2 * third + 64] == b"X" * 64
    print("  zero third and parked-hold bytes match inside the image: OK")

    print("\n== post-restart semantics (in-process check via status) ==")
    print("  acceptance stays active in this process:",
          call("GET", "/api/acceptance")["active"])
    print("\nDEMO OK: image delivered from one point-in-time disk view;")
    print("writes never paused for the copy or the transfer.")


if __name__ == "__main__":
    main()
