"""Safe paginated GMGN activity backfill; research-only, never executes trades."""
import json, os, re, subprocess, time
from datetime import datetime, timezone
from pathlib import Path
CHAINS=("sol","bsc","base","eth")
WALLET=os.environ.get("BACKFILL_WALLET","0x7bf30399dba8051c2bf191afe2cd07ea4e064625").strip()
try: LIMIT=int(os.environ.get("GMGN_ACTIVITY_LIMIT","100"))
except ValueError: LIMIT=100
if not 1 <= LIMIT <= 200: raise SystemExit("GMGN_ACTIVITY_LIMIT must be between 1 and 200")
MAX_PAGES=1300
OUT=Path("wallet_archive/raw/gmgn/activity")

class BackfillError(RuntimeError):
    def __init__(self,message,returncode=None,stderr=""):
        super().__init__(message); self.returncode=returncode; self.stderr=str(stderr or "")[-3000:]


class RateLimitError(BackfillError):
    def __init__(self, message, reset_at=None, returncode=None, stderr=""):
        super().__init__(message, returncode, stderr)
        self.reset_at = reset_at


def parse_rate_limit_reset(detail):
    """Read GMGN's explicit UTC reset time; never guess when it is safe to retry."""
    match = re.search(
        r"Rate limit resets at (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) GMT([+-]\d{2}:\d{2})",
        str(detail or ""),
        flags=re.IGNORECASE,
    )
    if not match:
        return None
    try:
        offset = match.group(2)
        return datetime.strptime(
            match.group(1) + offset, "%Y-%m-%d %H:%M:%S%z"
        ).astimezone(timezone.utc)
    except ValueError:
        return None

def atomic_json_write(path,payload):
    path=Path(path); path.parent.mkdir(parents=True,exist_ok=True); tmp=path.with_suffix(path.suffix+".tmp")
    tmp.write_text(json.dumps(payload,ensure_ascii=False,indent=2)+"\n",encoding="utf-8"); os.replace(tmp,path)

def parse_output(stdout):
    lines = [line for line in str(stdout or "").splitlines()
             if not line.lstrip().startswith("[gmgn-cli]")]
    cleaned = "\n".join(lines).strip()
    try:
        whole = json.loads(cleaned)
        if isinstance(whole, dict):
            return whole
    except json.JSONDecodeError:
        pass
    start = cleaned.find("{")
    if start >= 0:
        try:
            value, _ = json.JSONDecoder().raw_decode(cleaned[start:])
            if isinstance(value, dict):
                return value
        except json.JSONDecodeError:
            pass
    raise BackfillError("GMGN CLI returned no parseable JSON object")

def extract_rows_cursor(obj):
    data=None
    for key in ("activities","list","data"):
        if key in obj and obj.get(key) is not None: data=obj.get(key); break
    nested={}
    if isinstance(data,dict):
        nested=data; data=next((nested[k] for k in ("activities","list","data") if isinstance(nested.get(k),list)),None)
    if not isinstance(data,list): raise BackfillError("GMGN response has no activity list; refusing to record empty history")
    pg=obj.get("pagination") if isinstance(obj.get("pagination"),dict) else {}
    cursor=obj.get("next") or obj.get("next_cursor") or obj.get("nextCursor") or obj.get("next_page_token") or pg.get("next") or pg.get("next_cursor") or pg.get("nextCursor") or pg.get("cursor") or nested.get("next") or nested.get("next_cursor") or nested.get("nextCursor")
    more=obj.get("has_more",pg.get("has_more"))
    if more is None: more=nested.get("has_more")
    last=obj.get("is_last_page",pg.get("is_last_page"))
    if last is None: last=nested.get("is_last_page")
    return data,(str(cursor) if cursor else None),more,last

def run_cli(chain,wallet,limit,cursor=None):
    cmd=["npx","--yes","gmgn-cli","portfolio","activity","--chain",chain,"--wallet",wallet,"--limit",str(limit),"--type","buy","--type","sell","--raw"]
    if cursor: cmd.extend(["--cursor",cursor])
    try: p=subprocess.run(cmd,env=os.environ.copy(),capture_output=True,text=True,timeout=120)
    except Exception as exc: raise BackfillError("GMGN CLI invocation failed: "+str(exc)) from exc
    if p.returncode:
        detail = (p.stderr or "") + "\\n" + (p.stdout or "")
        lowered = detail.lower()
        if "429" in lowered or "rate_limit" in lowered or "rate limit" in lowered or "限频" in detail or "频率" in detail:
            raise RateLimitError(
                "GMGN rate limit received; checkpoint remains resumable",
                reset_at=parse_rate_limit_reset(detail),
                returncode=p.returncode,
                stderr=detail,
            )
        raise BackfillError("GMGN CLI exited with status "+str(p.returncode),p.returncode,p.stderr)
    return parse_output(p.stdout)

def wallet_key(chain,wallet):
    # EVM addresses are case-insensitive; Solana base58 addresses are not.
    value=str(wallet or "").strip()
    return value.lower() if chain in ("bsc","base","eth") else value

def _identity_value(value):
    if value is None:
        return ""
    try:
        return format(float(value), ".12g")
    except (TypeError, ValueError):
        return str(value).strip()


def identity(row):
    """Keep distinct token legs and buy/sell sides inside one transaction."""
    tx = row.get("tx_hash") or row.get("transaction_hash") or row.get("transactionHash") or row.get("txHash") or row.get("id")
    token = row.get("token") if isinstance(row.get("token"), dict) else {}
    chain = str(row.get("chain") or row.get("chain_name") or "").strip().lower()
    address = str(row.get("token_address") or row.get("base_address") or row.get("address") or token.get("address") or "").strip()
    if chain in ("bsc", "base", "eth", "ethereum", "bnb"):
        address = address.lower()
    side = str(row.get("side") or row.get("event_type") or row.get("type") or "").strip().lower()
    amount = _identity_value(
        row.get("amount_usd") or row.get("cost_usd") or row.get("buy_cost_usd")
        or row.get("usd") or row.get("usd_value") or row.get("value_usd")
    )
    price = _identity_value(row.get("price_usd") or row.get("price") or row.get("priceUsd"))
    if tx:
        return ("tx", str(tx).strip().lower(), chain, address, side, amount, price)
    timestamp = _sort_timestamp({
        "timestamp": row.get("trade_timestamp") or row.get("timestamp") or row.get("time")
    })
    return ("fallback", chain, address, timestamp, side, amount, price)

def _sort_timestamp(row):
    value=row.get("timestamp") or row.get("trade_timestamp") or 0
    try:
        number=int(float(value))
    except (TypeError,ValueError):
        try:
            number=int(datetime.fromisoformat(str(value).replace("Z","+00:00")).timestamp())
        except (TypeError,ValueError,OverflowError):
            return 0
    return number//1000 if number>10**12 else number


def _missing(value):
    return value is None or value == "" or value == [] or value == {}


def merge_activity_record(existing, incoming):
    """Merge repeated observations without erasing first-seen static evidence."""
    merged = dict(existing)
    static_fields = {
        "wallet", "chain", "chain_name", "timestamp", "trade_timestamp",
        "transaction_hash", "tx_hash", "transactionHash", "txHash", "id",
        "token_address", "base_address", "address", "side", "event_type", "type",
        "symbol", "amount_usd", "cost_usd", "buy_cost_usd", "usd", "usd_value",
        "value_usd", "price_usd", "price", "priceUsd", "is_open_or_close",
    }
    first_time_fields = {"first_1_2x_timestamp", "first_1_5x_timestamp", "first_2x_timestamp"}
    for key, value in incoming.items():
        if _missing(value):
            continue
        old = merged.get(key)
        if key == "peak_multiple":
            try:
                merged[key] = max(float(old or 0), float(value or 0))
            except (TypeError, ValueError):
                if _missing(old):
                    merged[key] = value
        elif key in first_time_fields:
            old_ts = _sort_timestamp({"timestamp": old})
            new_ts = _sort_timestamp({"timestamp": value})
            if not old_ts or (new_ts and new_ts < old_ts):
                merged[key] = value
        elif key == "maker_tags":
            def values(v):
                if isinstance(v, (list, tuple, set)):
                    return [str(x).strip() for x in v if str(x).strip()]
                if isinstance(v, str):
                    return [x.strip() for x in v.split(",") if x.strip()]
                return []
            combined = list(dict.fromkeys(values(old) + values(value)))
            merged[key] = combined if isinstance(old, list) or isinstance(value, list) else ", ".join(combined)
        elif key == "maker_info" and isinstance(value, dict):
            old_info = old if isinstance(old, dict) else {}
            new_info = {k: v for k, v in value.items() if not _missing(v)}
            old_info = {k: v for k, v in old_info.items() if not _missing(v)}
            merged[key] = {**new_info, **old_info}
        elif key in static_fields:
            old_missing = _missing(old)
            value_missing = _missing(value)
            if key != "is_open_or_close":
                old_missing = old_missing or old in (0, "0")
                value_missing = value_missing or value in (0, "0")
            if old_missing and not value_missing:
                merged[key] = value
        else:
            merged[key] = value
    return merged


def merge_rows(*groups):
    merged = {}
    for group in groups:
        for row in group or []:
            if not isinstance(row, dict):
                continue
            key = identity(row)
            if key in merged:
                merged[key] = merge_activity_record(merged[key], row)
            else:
                merged[key] = dict(row)
    return sorted(merged.values(), key=_sort_timestamp)

def fetch_chain(chain,wallet,limit,out_dir=OUT,runner=run_cli):
    out_dir=Path(out_dir); out_dir.mkdir(parents=True,exist_ok=True); stem=f"{chain}_{wallet_key(chain,wallet)}"
    archive=out_dir/f"{stem}.json"; checkpoint=out_dir/f"{stem}.partial.json"; status=out_dir/f"{stem}.status.json"
    old_rows=[]
    if archive.exists():
        try:
            old=json.loads(archive.read_text(encoding="utf-8"))
            if wallet_key(chain,old.get("wallet",""))==wallet_key(chain,wallet) and old.get("chain")==chain and isinstance(old.get("records"),list): old_rows=old["records"]
        except Exception as exc: raise BackfillError("Existing archive unreadable; refusing overwrite: "+str(exc))
    for item in old_rows:
        if isinstance(item,dict): item.setdefault("chain",chain); item.setdefault("wallet",wallet)
    rows=[]; cursor=None
    if checkpoint.exists():
        try:
            saved=json.loads(checkpoint.read_text(encoding="utf-8"))
            if wallet_key(chain,saved.get("wallet",""))==wallet_key(chain,wallet) and saved.get("chain")==chain and isinstance(saved.get("records"),list): rows=saved["records"]; cursor=saved.get("next_cursor")
        except Exception as exc: raise BackfillError("Checkpoint unreadable; refusing discard: "+str(exc))
    for item in rows:
        if isinstance(item,dict): item.setdefault("chain",chain); item.setdefault("wallet",wallet)
    seen={cursor} if cursor else set(); pages=0; rate_limit_waits=0
    max_rate_waits = max(0, int(os.environ.get("GMGN_MAX_429_WAITS", "3")))
    max_wait_seconds = max(0, int(os.environ.get("GMGN_MAX_429_WAIT_SECONDS", "900")))
    while True:
        if pages>=MAX_PAGES: raise BackfillError(f"Pagination safety limit reached ({MAX_PAGES}); checkpoint kept for the next run")
        try:
            obj=runner(chain,wallet,limit,cursor)
        except RateLimitError as exc:
            if exc.reset_at is None:
                raise BackfillError(
                    "GMGN returned HTTP 429 without a trustworthy reset time; stopped without retry. "
                    "The saved checkpoint will resume from its last cursor on the next run.",
                    exc.returncode, exc.stderr
                ) from exc
            wait_seconds = max(0.0, (exc.reset_at - datetime.now(timezone.utc)).total_seconds()) + 5.0
            if rate_limit_waits >= max_rate_waits or wait_seconds > max_wait_seconds:
                raise BackfillError(
                    f"GMGN 429 reset is {wait_seconds:.0f}s away or wait budget is exhausted; "
                    "stopped safely. The saved checkpoint will resume from its last cursor.",
                    exc.returncode, exc.stderr
                ) from exc
            rate_limit_waits += 1
            print(f"GMGN 429: waiting {wait_seconds:.0f}s until provider reset before retrying the same cursor.")
            time.sleep(wait_seconds)
            continue
        page,next_cursor,more,last=extract_rows_cursor(obj); pages+=1
        for item in page:
            if isinstance(item,dict): item.setdefault("chain",chain); item.setdefault("wallet",wallet)
        rows=merge_rows(rows,page)
        atomic_json_write(checkpoint,{"schema_version":2,"source":"gmgn","endpoint":"portfolio/activity","wallet":wallet,"chain":chain,"fetched_at":int(time.time()),"pages_fetched_this_run":pages,"next_cursor":next_cursor,"records":rows})
        print(f"{chain}: page={pages} page_rows={len(page)} accumulated={len(rows)}")
        if last is True or more is False:
            break
        if next_cursor:
            if next_cursor in seen: raise BackfillError("Repeated GMGN cursor; stopping infinite pagination")
            seen.add(next_cursor); cursor=next_cursor; time.sleep(.25); continue
        if len(page)<limit: break
        if len(page)>=limit: raise BackfillError("Full GMGN page has no next cursor; completeness unverified. Checkpoint kept; completed archive unchanged.")
        break
    combined=merge_rows(old_rows,rows)
    atomic_json_write(archive,{"schema_version":2,"source":"gmgn","endpoint":"portfolio/activity","wallet":wallet,"chain":chain,"fetched_at":int(time.time()),"pages_fetched_this_run":pages,"previous_records":len(old_rows),"new_records":len(rows),"total_records":len(combined),"records":combined})
    checkpoint.unlink(missing_ok=True)
    atomic_json_write(status,{"schema_version":1,"source":"gmgn","endpoint":"portfolio/activity","wallet":wallet,"chain":chain,"status":"complete","pages_fetched":pages,"records_fetched":len(rows),"archive_records":len(combined),"fetched_at":int(time.time()),"error":None})
    return {"chain":chain,"pages":pages,"fetched":len(rows),"archive":len(combined)}

def write_failure_status(chain, wallet, error, out_dir=OUT):
    """Record the failed attempt without invalidating a previously complete archive."""
    out_dir = Path(out_dir)
    stem = f"{chain}_{wallet_key(chain, wallet)}"
    status_path = out_dir / f"{stem}.status.json"
    archive_path = out_dir / f"{stem}.json"
    payload = {
        "schema_version": 1, "source": "gmgn", "endpoint": "portfolio/activity",
        "wallet": wallet, "chain": chain, "status": "failed_or_incomplete",
        "fetched_at": int(time.time()), "error": str(error),
        "returncode": getattr(error, "returncode", None),
        "stderr": getattr(error, "stderr", ""),
    }
    if archive_path.exists() and status_path.exists():
        try:
            previous = json.loads(status_path.read_text(encoding="utf-8"))
            if previous.get("status") == "complete":
                payload["status"] = "complete"
                payload["last_attempt_status"] = "failed_or_incomplete"
                payload["last_attempt_error"] = str(error)
        except (OSError, ValueError):
            pass
    atomic_json_write(status_path, payload)


def selected_chains():
    requested = os.environ.get("BACKFILL_CHAIN", "").strip().lower()
    if not requested:
        return CHAINS
    if requested not in CHAINS:
        raise SystemExit(f"BACKFILL_CHAIN must be one of: {', '.join(CHAINS)}")
    return (requested,)


def main():
    if not WALLET: raise SystemExit("BACKFILL_WALLET is required")
    chains = selected_chains()
    if not os.environ.get("GMGN_API_KEY", "").strip():
        OUT.mkdir(parents=True, exist_ok=True)
        for chain in chains:
            atomic_json_write(OUT/f"{chain}_{wallet_key(chain,WALLET)}.status.json", {"schema_version":1,"source":"gmgn","endpoint":"portfolio/activity","wallet":WALLET,"chain":chain,"status":"failed_or_incomplete","fetched_at":int(time.time()),"error":"GMGN_API_KEY is missing","returncode":None,"stderr":""})
        raise SystemExit("GMGN_API_KEY is missing; no provider requests were made")
    OUT.mkdir(parents=True,exist_ok=True); results=[]; errors=[]
    for chain in chains:
        try: results.append(fetch_chain(chain,WALLET,LIMIT))
        except Exception as exc:
            write_failure_status(chain, WALLET, exc, OUT)
            print(f"ERROR chain={chain}: {exc}")
            if getattr(exc,"stderr",""): print("STDERR: "+exc.stderr)
            errors.append(chain)
    print("=== BACKFILL RESULT ==="); print("WALLET="+WALLET); print("CHAINS_COMPLETE="+str(len(results))); print("CHAINS_FAILED_OR_INCOMPLETE="+(",".join(errors) if errors else "none")); print(json.dumps(results,ensure_ascii=False))
    if errors: raise SystemExit(1)

if __name__=="__main__": main()