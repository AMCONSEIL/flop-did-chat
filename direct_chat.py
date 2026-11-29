"""Local bridge to a pinned FLOP SDK. All state changes use the chat's lock."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from urllib.parse import urlsplit
import urllib.error
import urllib.request

BASE = Path(__file__).resolve().parent
FEE_CAP = 20_000_000_000_000_000
RAW = 10**18
HASH = re.compile(r"0x[0-9a-f]{64}")
COMMUNITY_ISSUES = (1608, 1593, 743, 1618)
URL_RE = re.compile(r"https://([a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*\.[a-zA-Z]{2,63})(?=[:/?#\s\"`'\)\]>,;]|(?:\.(?=\s|$))|$)")
NON_MINER_DOMAINS = (
    "github.com", "githubusercontent.com", "githubassets.com", "githubcopilot.com",
    "githubstatus.com", "github.blog", "github.io", "github.community", "githubuniverse.com",
    "amazonaws.com", "flop.network", "flop.finance", "flopscan.io", "npmjs.com",
    "huggingface.co", "x.com", "twitter.com", "cloudflare.com", "discord.gg",
    "discord.com", "t.me", "youtube.com", "youtu.be", "chatgpt.com", "openai.com",
    "w3.org", "schema.org", "shields.io", "opencollective.com",
    "example.com", "example.org", "example.net",
)
SAFE_ERROR_CODES = {
    "DIRECT_RUNTIME_UNSUPPORTED",
    "DIRECT_NETWORK_MISMATCH",
    "DIRECT_MODEL_MISMATCH",
    "DIRECT_MINER_INACTIVE",
    "DIRECT_INSUFFICIENT_BALANCE",
    "DIRECT_FEE_EXCEEDS_CAP",
    "DIRECT_NOT_EXPIRED",
}

def model_slug(value):
    return isinstance(value, str) and len(value) <= 200 and bool(re.fullmatch(r"[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*", value))

def valid_origin(value):
    if not isinstance(value, str):
        return None
    try:
        endpoint = urlsplit(value.strip())
    except ValueError:
        return None
    if (endpoint.scheme != "https" or not endpoint.hostname
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*\.[a-zA-Z]{2,}", endpoint.netloc)
            or endpoint.path not in ("", "/") or endpoint.query or endpoint.fragment):
        return None
    host = endpoint.hostname.lower()
    if host.split(".")[-1] in {"localhost", "local", "internal", "lan", "home", "test", "invalid"}:
        return None
    return "https://" + endpoint.netloc.lower()

def is_non_miner_host(origin):
    host = urlsplit(origin).hostname.lower()
    return any(host == d or host.endswith("." + d) for d in NON_MINER_DOMAINS)

def excluded_miners(path, parse_identity, error):
    blocked = set()
    if path.exists():
        try:
            if path.stat().st_size > 16_384:
                return blocked
            entries = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(entries, list):
                for item in entries[:50]:
                    if isinstance(item, str):
                        try:
                            blocked.add(parse_identity(item)["address"])
                        except (ValueError, error):
                            pass
        except (ValueError, OSError):
            pass
    return blocked

def _extract_origins(text, found, seen, limit=25):
    for match in URL_RE.finditer(text):
        origin = valid_origin("https://" + match.group(1))
        if not origin or origin in seen or is_non_miner_host(origin):
            continue
        seen.add(origin)
        host = urlsplit(origin).hostname or "miner"
        found.append({"name": host.split(".")[0][:80] or host[:80], "endpoint": origin})
        if len(found) >= limit:
            return True
    return False

def fetch_community_endpoints(issues=COMMUNITY_ISSUES, timeout=8):
    found = []
    seen = set()
    api_limited = False
    for num in issues:
        issue_texts = []
        if not api_limited:
            for url in (f"https://api.github.com/repos/flop-labs/network/issues/{num}",
                        f"https://api.github.com/repos/flop-labs/network/issues/{num}/comments?per_page=100"):
                try:
                    req = urllib.request.Request(url, headers={
                        "User-Agent": "FLOP-DID-Chat/0.3.1",
                        "Accept": "application/vnd.github+json",
                    })
                    with urllib.request.urlopen(req, timeout=timeout) as resp:
                        if getattr(resp, "status", 200) != 200:
                            continue
                        data = json.loads(resp.read(512_000).decode("utf-8", errors="replace"))
                    items = data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])
                    for item in items:
                        body = item.get("body") if isinstance(item, dict) else None
                        if isinstance(body, str):
                            issue_texts.append(body)
                except urllib.error.HTTPError as err:
                    if err.code in (403, 429):
                        api_limited = True
                        break
                except Exception:
                    continue
        if not issue_texts:
            # Fallback to the public issue HTML page when the unauthenticated GitHub API is rate-limited.
            try:
                req = urllib.request.Request(
                    f"https://github.com/flop-labs/network/issues/{num}",
                    headers={"User-Agent": "FLOP-DID-Chat/0.3.1"},
                )
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    if getattr(resp, "status", 200) == 200:
                        issue_texts.append(resp.read(1_500_000).decode("utf-8", errors="replace"))
            except Exception:
                continue
        for body in issue_texts:
            if _extract_origins(body, found, seen):
                return found
    return found

def configured_miners(path, parse_identity, error):
    miners = []
    if path.exists():
        try:
            if path.stat().st_size > 16_384:
                return miners
            entries = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(entries, list) or len(entries) > 20:
                return miners
            for entry in entries:
                if not isinstance(entry, dict) or not all(isinstance(entry.get(k), str)
                                                          for k in ("name", "address", "endpoint")):
                    continue
                origin = valid_origin(entry["endpoint"])
                if not origin or not entry["name"].strip() or len(entry["name"]) > 80:
                    continue
                try:
                    address = parse_identity(entry["address"])["address"]
                    if address != entry["address"]:
                        continue
                except (ValueError, error):
                    continue
                if address not in {miner["address"] for miner in miners}:
                    pin = entry.get("enclaveKey")
                    if pin is not None and not (isinstance(pin, str) and re.fullmatch(r"[a-f0-9]{64}", pin)):
                        continue
                    miners.append({"name": entry["name"], "address": address, "endpoint": origin,
                                   **({"enclaveKey": pin} if pin else {})})
        except (ValueError, OSError):
            pass
    return miners


class Direct:
    def __init__(self, chat, error, parse_identity):
        self.chat, self.error, self.parse_identity = chat, error, parse_identity
        self.miners_path = chat.ledger.path.with_name("direct-miners.json")
        self.excluded_path = chat.ledger.path.with_name("excluded-miners.json")
        self.miners = configured_miners(self.miners_path, parse_identity, error)
        self.excluded = excluded_miners(self.excluded_path, parse_identity, error)
        self.live_miners = []
        self.probed_at = None
        self.probed_block = None
        self.node = shutil.which("node")
        self.available = bool(self.node and (BASE / "node_modules/@flop-labs/sdk/package.json").is_file())
        self.job = None

    def active(self):
        return bool(self.job and self.job["phase"] in {"checking", "review", "signing", "submitted", "opened", "verified"})

    def snapshot(self):
        return {"available": self.available, "miners": self.miners,
                "live_miners": self.live_miners, "probed_at": self.probed_at, "probed_block": self.probed_block,
                "job": {k: v for k, v in self.job.items() if k not in {"process", "payload", "row"}}
                if self.job and self.job["address"] == (self.chat.account or {}).get("address") else None}

    def start_probe_process(self):
        names = ("SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "LANG")
        env = {name: os.environ[name] for name in names if name in os.environ}
        return subprocess.Popen([self.node, str(BASE / "miner_probe.mjs")], cwd=BASE, env=env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def run_probe(self, candidates):
        payload = {"miners": candidates[:30]}
        try:
            with self.start_probe_process() as process:
                try:
                    output, _ = process.communicate(json.dumps(payload) + "\n", timeout=40)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate()
                    raise
            result = json.loads(output)
        except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
            raise self.error("DIRECT_PROBE_UNAVAILABLE", 503) from None
        if not isinstance(result, dict) or not result.get("ok"):
            code = result.get("error_code") if isinstance(result, dict) else None
            if code in SAFE_ERROR_CODES:
                raise self.error(code, 503)
            raise self.error("DIRECT_PROBE_UNAVAILABLE", 503)
        return result

    def discover(self, body):
        c = self.chat
        with c.lock:
            if not self.available:
                raise self.error("DIRECT_UNAVAILABLE", 503)
            self.miners = configured_miners(self.miners_path, self.parse_identity, self.error)
            self.excluded = excluded_miners(self.excluded_path, self.parse_identity, self.error)
            account_addr = (c.account or {}).get("address")
            local = [dict(m) for m in self.miners]
            include_community = body.get("include_community", True) is not False
        candidates = []
        seen_origins = set()
        for m in local:
            origin = m["endpoint"].lower()
            seen_origins.add(origin)
            candidates.append(m)
        if include_community:
            for item in fetch_community_endpoints():
                origin = item["endpoint"].lower()
                if origin not in seen_origins:
                    seen_origins.add(origin)
                    candidates.append(item)
        if not candidates:
            with c.lock:
                self.live_miners = []
                self.probed_at = int(c.clock() * 1000)
                return c.snapshot()
        result = self.run_probe(candidates)
        probed = []
        seen_addrs = set()
        with c.lock:
            excluded = set(self.excluded)
            if account_addr:
                excluded.add(account_addr)
            for item in result.get("miners") or []:
                if not isinstance(item, dict):
                    continue
                addr = item.get("address")
                if addr and addr in excluded:
                    continue
                if addr and addr in seen_addrs:
                    continue
                if addr:
                    seen_addrs.add(addr)
                probed.append({
                    "name": str(item.get("name") or "miner")[:80],
                    "address": addr,
                    "endpoint": item.get("endpoint"),
                    "status": item.get("status") or "offline",
                    "ready": bool(item.get("ready")),
                    "model": item.get("model"),
                    "registry_model": item.get("registry_model"),
                    "worker_version": item.get("worker_version"),
                    "free_balance_raw": item.get("free_balance_raw"),
                    "min_balance_ok": bool(item.get("min_balance_ok")),
                })
            # Ready miners sorted by highest free balance first, then non-ready miners.
            probed.sort(key=lambda m: (not m["ready"], -(int(m["free_balance_raw"] or "0") if str(m["free_balance_raw"] or "").isdigit() else 0), m["name"].lower()))
            self.live_miners = probed
            self.probed_at = int(c.clock() * 1000)
            self.probed_block = result.get("block") if isinstance(result.get("block"), int) else None
            return c.snapshot()

    def add_miner(self, body):
        c = self.chat
        origin = valid_origin(body.get("endpoint"))
        if not origin:
            raise self.error("DIRECT_MINER_INVALID")
        raw_name = body.get("name")
        name = raw_name.strip()[:80] if isinstance(raw_name, str) and raw_name.strip() else (urlsplit(origin).hostname or "miner")[:80]
        with c.lock:
            if not self.available:
                raise self.error("DIRECT_UNAVAILABLE", 503)
            account_addr = (c.account or {}).get("address")
            excluded = set(self.excluded)
            if account_addr:
                excluded.add(account_addr)
        result = self.run_probe([{"name": name, "endpoint": origin}])
        items = result.get("miners") or []
        probed = items[0] if items else None
        addr = probed.get("address") if isinstance(probed, dict) else None
        if not addr or probed.get("status") in {"offline", "proof_invalid"} or addr in excluded:
            raise self.error("DIRECT_MINER_INVALID")
        with c.lock:
            current = configured_miners(self.miners_path, self.parse_identity, self.error)
            updated = [m for m in current if m["address"] != addr and m["endpoint"].lower() != origin]
            if len(updated) >= 20:
                raise self.error("DIRECT_MINER_INVALID")
            updated.append({"name": name, "address": addr, "endpoint": origin})
            self.miners_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.miners_path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(updated, fh, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.miners_path)
            self.miners = updated
            self.live_miners = [m for m in self.live_miners if m.get("address") != addr and (m.get("endpoint") or "").lower() != origin]
            self.live_miners.insert(0, {
                "name": name, "address": addr, "endpoint": origin,
                "status": probed.get("status") or "offline", "ready": bool(probed.get("ready")),
                "model": probed.get("model"), "registry_model": probed.get("registry_model"),
                "worker_version": probed.get("worker_version"), "free_balance_raw": probed.get("free_balance_raw"),
                "min_balance_ok": bool(probed.get("min_balance_ok")),
            })
            self.probed_at = int(c.clock() * 1000)
            return c.snapshot()

    def _find_miner(self, address):
        miner = next((m for m in self.miners if m["address"] == address), None)
        if miner:
            return miner
        live = next((m for m in self.live_miners if m.get("address") == address and m.get("ready") and valid_origin(m.get("endpoint"))), None)
        if live:
            return {"name": live["name"], "address": live["address"], "endpoint": live["endpoint"]}
        return None

    def prepare(self, body):
        c = self.chat
        with c.lock:
            source = c.direct_candidate
            if not self.available:
                raise self.error("DIRECT_UNAVAILABLE", 503)
            if not source or body.get("request_id") != source["id"] or not c.direct_allowed(source):
                raise self.error("DIRECT_NOT_ALLOWED", 409)
            miner = self._find_miner(body.get("miner"))
            address = c.account["address"]
            if not miner or miner["address"] == address or miner["address"] in self.excluded:
                raise self.error("DIRECT_MINER_INVALID")
            value = str(body.get("escrow", "0.05"))
            if not re.fullmatch(r"(?:0|[1-9][0-9]{0,17})(?:\.[0-9]{1,18})?", value):
                raise self.error("AMOUNT_INVALID")
            whole, _, fraction = value.partition(".")
            escrow = int(whole) * RAW + int(fraction.ljust(18, "0"))
            if escrow <= 0:
                raise self.error("AMOUNT_INVALID")
            charge = c.decimal_cost(escrow + FEE_CAP)
            if charge > source["cap"] or charge > c.request_cap or c.session_commitment() + charge > c.session_cap:
                raise self.error("SESSION_LIMIT", 403)
            self.job = job = {"id": "direct-" + source["id"][5:], "source_id": source["id"],
                              "address": address, "miner": miner, "model": source["model"], "escrow_raw": str(escrow), "phase": "checking"}
            worker_input = {"address": address, "miner": miner["address"], "endpoint": miner["endpoint"],
                            "model": source["model"], "messages": source["messages"], "maxTokens": source["tokens"],
                            "keyType": c.account["type"], "enclaveKey": miner.get("enclaveKey"), "duration": 1200,
                            "escrow": str(escrow), "fee_cap": str(FEE_CAP)}
            threading.Thread(target=self.run, args=(job, worker_input), daemon=True).start()
            return c.snapshot()

    def sign(self, body):
        with self.chat.lock:
            job = self.current(body, "review")
            job["phase"] = "signing"
            return {"payload": job["payload"], "preview": job["preview"]}

    def current(self, body, phase):
        job = self.job
        if (not job or job["id"] != body.get("id") or job["phase"] != phase
                or job["address"] != (self.chat.account or {}).get("address")
                or job["preview"]["expires_at"] <= time.time() * 1000):
            raise self.error("DIRECT_PREVIEW_EXPIRED", 409)
        return job

    def refund_prepare(self, body):
        c = self.chat
        with c.lock:
            ident = body.get("id")
            row = c.ledger.rows.get(ident) if isinstance(ident, str) else None
            if (not self.available or self.active() or not row or row.get("route") != "direct"
                    or row.get("state") in {"settled", "released"}
                    or row.get("address") != (c.account or {}).get("address")
                    or not isinstance(row.get("channel_id"), str) or not HASH.fullmatch(row["channel_id"])):
                raise self.error("DIRECT_NOT_ALLOWED", 409)
            address = c.account["address"]
            miner = next((m for m in self.miners if m["address"] == row["miner"]), None) or {
                "name": row["miner"][:10] + "…" + row["miner"][-6:], "address": row["miner"], "endpoint": "",
            }
            self.job = job = {"id": "refund-" + ident, "kind": "refund", "row_id": ident, "source_id": row.get("gateway_request_id"),
                              "address": address, "miner": miner, "model": row.get("model") or "direct",
                              "escrow_raw": str(row.get("escrow_raw") or "0"), "phase": "checking"}
            worker_input = {"action": "refund", "address": address, "miner": row["miner"],
                            "channel_id": row["channel_id"], "model": row.get("model") or "direct",
                            "keyType": c.account["type"], "fee_cap": str(FEE_CAP)}
            threading.Thread(target=self.run, args=(job, worker_input), daemon=True).start()
            return c.snapshot()

    def submit(self, body):
        c = self.chat
        with c.lock:
            job = self.current(body, "signing")
            signature = body.get("signature")
            if not isinstance(signature, str) or not re.fullmatch(r"0x(?:00|01)?[0-9a-fA-F]{128}", signature):
                raise self.error("SIGNATURE_INVALID")
            if job.get("kind") == "refund":
                row = c.ledger.rows.get(job["row_id"])
                if not row or row.get("state") in {"settled", "released"}:
                    raise self.error("DIRECT_NOT_ALLOWED", 409)
                row["local_state"] = "refunding"
                c.ledger.save()
                job.update(row=row, phase="submitted")
                job["process"].stdin.write(json.dumps({"signature": signature}) + "\n")
                job["process"].stdin.flush()
                return c.snapshot()
            if job["id"] in c.ledger.rows or c.unresolved():
                raise self.error("RECONCILE_REQUIRED", 409)
            preview = job["preview"]
            row = {"request_id": job["id"], "gateway_request_id": job["source_id"], "route": "direct",
                   "address": job["address"], "model": job["model"], "escrow_raw": job["escrow_raw"], "miner": job["miner"]["address"],
                   "channel_id": preview["channel_id"], "scan_from": preview["scan_from"],
                   "created_at": int(c.clock() * 1000), "state": "unknown", "local_state": "sending",
                   "response_received": False, "reserved_spend": float(c.decimal_cost(int(job["escrow_raw"]))),
                   "settled_spend": None, "settled_spend_raw": None, "terminal_event": None,
                   "max_cost_flop": str(c.decimal_cost(int(job["escrow_raw"]) + FEE_CAP)), "max_tokens": preview["max_tokens"],
                   "opening_fee_estimate_raw": preview["fee"], "opening_fee_cap_raw": str(FEE_CAP)}
            c.ledger.rows[job["id"]] = row
            try:
                c.ledger.save()  # Required before the worker can broadcast.
            except OSError:
                c.ledger.rows.pop(job["id"])
                raise
            job.update(row=row, phase="submitted")
            job["process"].stdin.write(json.dumps({"signature": signature}) + "\n")
            job["process"].stdin.flush()
            return c.snapshot()

    def cancel(self, body):
        with self.chat.lock:
            job = self.job
            if (job and job["id"] == body.get("id") and job["phase"] in {"checking", "review", "signing"}
                    and job["address"] == (self.chat.account or {}).get("address")):
                job["phase"] = "cancelled"
                if job.get("process"):
                    job["process"].terminate()
            return self.chat.snapshot()

    def start_process(self):
        # The wallet's long-lived key and the gateway bearer never reach this child.
        names = ("SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "LANG")
        env = {name: os.environ[name] for name in names if name in os.environ}
        return subprocess.Popen([self.node, str(BASE / "direct_worker.mjs")], cwd=BASE, env=env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def run(self, job, worker_input):
        process = None
        timer = None
        try:
            process = self.start_process()
            with self.chat.lock:
                if self.job is not job or job["phase"] == "cancelled":
                    return
                job["process"] = process
            process.stdin.write(json.dumps(worker_input) + "\n")
            process.stdin.flush()
            for line in process.stdout:
                event = json.loads(line)
                with self.chat.lock:
                    if job["phase"] == "cancelled":
                        break
                    phase = event["phase"]
                    if phase == "review":
                        job.update(phase=phase, preview=event["preview"], payload=event["payload"])
                        timer = threading.Timer(65, self.expire, args=(job,))
                        timer.daemon = True
                        timer.start()
                    elif phase == "opened":
                        job.update(phase=phase, opening_tx=event["tx"])
                        job["row"]["opening_tx"] = event["tx"]
                        self.chat.ledger.save()
                    elif phase == "verified":
                        job.update(phase=phase, reply=event["reply"])
                        job["row"]["response_received"] = True
                        self.chat.ledger.save()
                    elif phase in {"settled", "released"}:
                        self.apply_final(job["row"], event)
                        job["phase"] = phase
                    elif phase == "not_submitted":
                        code = event.get("error_code")
                        if code in SAFE_ERROR_CODES:
                            job["error_code"] = code
                            runtime = event.get("runtime")
                            if type(runtime) is int and 0 <= runtime <= 2**32 - 1:
                                job["runtime"] = runtime
                        if job.get("row"):
                            if job.get("kind") == "refund":
                                job["row"]["local_state"] = "needs_receipt"
                            else:
                                job["row"].update(state="released", local_state="not_submitted")
                            self.chat.ledger.save()
                        job["phase"] = "stopped"
        except (OSError, ValueError, KeyError):
            pass
        finally:
            if timer:
                timer.cancel()
            if process:
                if process.poll() is None:
                    process.kill()
                process.wait()
                process.stdin.close()
                process.stdout.close()
            with self.chat.lock:
                if job["phase"] not in {"settled", "released", "cancelled", "stopped"}:
                    row = job.get("row")
                    job["phase"] = "reconcile" if row else "stopped"
                    if row:
                        row["local_state"] = "needs_receipt"
                        self.chat.ledger.save()
                job.pop("payload", None)
                job.pop("process", None)

    def expire(self, job):
        with self.chat.lock:
            if job["phase"] in {"review", "signing"}:
                job["process"].terminate()

    def apply_final(self, row, event):
        phase, tx = event["phase"], event["tx"]
        if not isinstance(tx, str) or not HASH.fullmatch(tx):
            raise ValueError("invalid finalized transaction")
        update = {"state": phase, "local_state": "reconciled", "terminal_event": tx,
                  "refundable": False, "refund_method": None, "blocks_remaining": None}
        if phase == "settled":
            paid, burned = int(event["miner_paid_raw"]), int(event["burned_raw"])
            escrow = int(row["escrow_raw"])
            if int(event["aggregate_gn"]) < 0 or not 0 <= paid <= escrow or not 0 <= burned <= escrow - paid:
                raise ValueError("invalid finalized payment")
            update.update(settled_spend_raw=str(paid + burned), miner_paid_raw=str(paid),
                          burned_raw=str(burned), settled_gn=str(int(event["aggregate_gn"])))
        row.update(update)
        self.chat.ledger.save()

    def reconcile(self, body):
        c = self.chat
        with c.lock:
            ident = body.get("id")
            if not isinstance(ident, str):
                raise self.error("DIRECT_NOT_ALLOWED", 409)
            row = c.ledger.rows.get(ident)
            if (not self.available or self.active() or not row or row.get("route") != "direct"
                    or row["address"] != (c.account or {}).get("address")):
                raise self.error("DIRECT_NOT_ALLOWED", 409)
            if row["state"] in {"settled", "released"}:
                return c.snapshot()
            if not isinstance(row.get("channel_id"), str) or not HASH.fullmatch(row["channel_id"]):
                raise self.error("RECONCILE_REQUIRED", 409)
            job = {"action": "reconcile", **{k: row[k] for k in ("address", "miner", "channel_id", "scan_from")}}
            try:
                with self.start_process() as process:
                    try:
                        output, _ = process.communicate(json.dumps(job) + "\n", timeout=35)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.communicate()
                        raise
                event = json.loads(output)
                if event["phase"] in {"settled", "released"}:
                    self.apply_final(row, event)
                    if self.job and self.job["id"] == ident:
                        self.job["phase"] = event["phase"]
                elif event["phase"] == "pending":
                    row.update(chain_state=event["chain_state"], scan_from=event.get("scan_from", row["scan_from"]),
                               refundable=bool(event.get("refundable")), refund_method=event.get("refund_method"),
                               blocks_remaining=event.get("blocks_remaining"))
                    c.ledger.save()
                else:
                    raise ValueError
            except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
                raise self.error("RECONCILE_REQUIRED", 409) from None
            return c.snapshot()
