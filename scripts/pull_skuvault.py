#!/usr/bin/env python3
"""
Weekly SkuVault pull for the 2027 Inventory Planner & Health dashboard.

What it does (replaces the manual Product Details export + Receiving History report):
  1. Pulls every product from SkuVault (SKU, cost, primary supplier, classification, quantity available).
  2. Pulls the full receiving history (SKU, received date, received quantity).
  3. FIFO aging: matches each SKU's quantity available to its most recent receipts and buckets
     the units 0-30 / 31-90 / 91-180 / 181-365 / 366+ days. Same rules as the old Health page:
     skips rows with no quantity, rows whose classification contains "DEMO", duplicate SKUs, and
     the excluded SKUs (SSTPURE, anything containing current / stock / retro);
     units with no receipt on record count as 366+.
  4. Writes:
       data/aging.csv          - one row per SKU in stock (feeds the Inventory Health tab)
       data/aging-meta.json    - as-of date and run stats
       inventory-values.csv    - one row per week (feeds the Goals tab). Re-running on the same
                                 day replaces that day's row.

Runs two ways:
  SkuVault API (GitHub Action):  python scripts/pull_skuvault.py
      needs env SKUVAULT_TENANT_TOKEN + SKUVAULT_USER_TOKEN
      (or SKUVAULT_EMAIL + SKUVAULT_PASSWORD, which are exchanged for tokens each run)
  From exported files (backup / testing):
      python scripts/pull_skuvault.py --product-csv "Product file.csv" --receiving-csv "Receiving History.csv"

Only the Python standard library is used, so the GitHub Action needs no installs.
"""
import argparse, csv, io, json, math, os, re, sys, time, urllib.error, urllib.request
from datetime import datetime, timedelta, timezone

# ─────────────────────────── settings you may want to change ───────────────────────────
# Which SkuVault quantity is valued. "QuantityAvailable" matches the old Health report.
# "QuantityOnHand" would also count units that are picked or on hold.
QTY_FIELD = "QuantityAvailable"

# Classifications containing this text (any case) are left out of everything (demo stock).
EXCLUDE_CLASS_PATTERN = r"demo"

# SKUs left out of everything (Health tab and goal value), per procurement:
# the SSTPURE fee SKU, and any SKU containing "current", "stock" or "retro" (any case).
EXCLUDE_SKU_PATTERN = r"^SSTPURE$|current|stock|retro"

# Goal-tracking inventory value (Goals tab). None = same as the Health tab total
# (full product list, quantity available × cost, after the exclusions above).
# Set to a warehouse code such as "TSGAZHQ2" to value only that warehouse's on-hand units instead.
GOAL_WAREHOUSE = None

# Suppliers left out of the goal-tracking value only. Empty: Miura and McLaren stock in this
# SkuVault account belongs to True Spec Golf (service inventory lives in a separate account).
GOAL_EXCLUDE_SUPPLIERS = set()

# Receipts are converted from UTC to warehouse local time (Arizona = UTC-7, no daylight saving).
WAREHOUSE_UTC_OFFSET_HOURS = -7
RECEIVING_HISTORY_START = "2015-01-01T00:00:00.0000000Z"
# ────────────────────────────────────────────────────────────────────────────────────────

BASE = os.environ.get("SKUVAULT_BASE", "https://app.skuvault.com/api").rstrip("/")
HEAVY_GAP_SECONDS = float(os.environ.get("SKUVAULT_HEAVY_GAP", "12.5"))  # Heavy calls: 5 per minute
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOCAL_TZ = timezone(timedelta(hours=WAREHOUSE_UTC_OFFSET_HOURS))

BUCKETS = ["0_30", "31_90", "91_180", "181_365", "366_plus"]
COLS = ["sku", "supplier", "classification", "qty_available", "unit_cost", "total_value",
        *[f"units_{b}" for b in BUCKETS], *[f"value_{b}" for b in BUCKETS],
        "oldest_unit_age_days", "avg_unit_age_days", "days_since_last_receipt",
        "units_without_receipt_history", "aged_value_91_plus"]
VALUE_COLS = ["date", "inventory_value", "total_value", "healthy_value", "unhealthy_value",
              "value_366_plus", "skus_in_stock"]


def log(msg):
    print(msg, flush=True)


# ─────────────────────────────── SkuVault API ───────────────────────────────
_last_heavy = 0.0


def post(path, body, heavy=True):
    """POST JSON to SkuVault, spacing heavy calls and retrying on 429 / transient errors."""
    global _last_heavy
    url = f"{BASE}/{path.lstrip('/')}"
    data = json.dumps(body).encode()
    for attempt in range(8):
        if heavy:
            wait = HEAVY_GAP_SECONDS - (time.time() - _last_heavy)
            if wait > 0:
                time.sleep(wait)
            _last_heavy = time.time()
        req = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Content-Type": "application/json", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                return json.loads(r.read().decode("utf-8-sig") or "{}")
        except urllib.error.HTTPError as e:
            if e.code == 429:
                reset_ms = float(e.headers.get("X-RateLimit-Reset") or 15000)
                log(f"  rate limited on {path}; waiting {reset_ms/1000:.0f}s")
                time.sleep(reset_ms / 1000 + 1)
                continue
            if e.code >= 500 and attempt < 7:
                time.sleep(10 * (attempt + 1))
                continue
            detail = e.read().decode(errors="replace")[:500]
            raise SystemExit(f"SkuVault {path} failed: HTTP {e.code} {detail}")
        except urllib.error.URLError as e:
            if attempt < 7:
                time.sleep(10 * (attempt + 1))
                continue
            raise SystemExit(f"SkuVault {path} unreachable: {e}")
    raise SystemExit(f"SkuVault {path}: gave up after repeated rate limiting")


def get_tokens():
    t, u = os.environ.get("SKUVAULT_TENANT_TOKEN"), os.environ.get("SKUVAULT_USER_TOKEN")
    if t and u:
        return {"TenantToken": t, "UserToken": u}
    email, pw = os.environ.get("SKUVAULT_EMAIL"), os.environ.get("SKUVAULT_PASSWORD")
    if email and pw:
        r = post("gettokens", {"Email": email, "Password": pw}, heavy=False)
        if not r.get("TenantToken"):
            raise SystemExit("SkuVault getTokens returned no tokens (check the email/password secrets).")
        return {"TenantToken": r["TenantToken"], "UserToken": r["UserToken"]}
    raise SystemExit("Missing SkuVault credentials: set SKUVAULT_TENANT_TOKEN and SKUVAULT_USER_TOKEN "
                     "(or SKUVAULT_EMAIL and SKUVAULT_PASSWORD) as repository secrets.")


def api_products(tok):
    out, page = [], 0
    while True:
        r = post("products/getProducts", {**tok, "PageNumber": page, "PageSize": 10000})
        if r.get("Errors"):
            log(f"  getProducts warnings: {r['Errors'][:3]}")
        batch = r.get("Products") or []
        log(f"  products page {page}: {len(batch)}")
        for p in batch:
            if p.get("IsAlternateSKU"):
                continue                      # alternate SKUs repeat the parent's stock
            sup = next((s.get("SupplierName") for s in (p.get("SupplierInfo") or []) if s.get("IsPrimary")), None)
            out.append({"sku": p.get("Sku") or "", "cost": p.get("Cost"),
                        "supplier": sup or p.get("Supplier") or "",
                        "classification": p.get("Classification") or "",
                        "qty": p.get(QTY_FIELD)})
        if len(batch) < 10000:
            return out
        page += 1


def api_warehouse_onhand(tok, code):
    """{sku: on-hand qty} for one warehouse code (getWarehouses is limited to 1 call/minute)."""
    r = post("inventory/getWarehouses", {**tok, "PageNumber": 0}, heavy=False)
    wid = next((w.get("Id") for w in r.get("Warehouses") or [] if str(w.get("Code", "")).upper() == code.upper()), None)
    if wid is None:
        raise SystemExit(f"Warehouse {code} not found. SkuVault has: {[w.get('Code') for w in r.get('Warehouses') or []]}")
    out, page = {}, 0
    while True:
        r = post("inventory/getWarehouseItemQuantities", {**tok, "WarehouseId": wid, "PageNumber": page, "PageSize": 10000})
        batch = r.get("ItemQuantities") or []
        log(f"  {code} quantities page {page}: {len(batch)}")
        for x in batch:
            out[str(x.get("Sku") or "").strip()] = to_num(x.get("Quantity")) or 0
        if len(batch) < 10000:
            return out
        page += 1


def utc_to_local_day(s):
    """'2026-12-07T16:56:18.257Z' (UTC) -> date in warehouse local time."""
    s = str(s or "").strip()
    if not s:
        return None
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2}):?(\d{2})?)?", s)
    if not m:
        return None
    y, mo, d, hh, mm, ss = (int(x) if x else 0 for x in m.groups())
    dt = datetime(y, mo, d, hh, mm, ss, tzinfo=timezone.utc)
    return dt.astimezone(LOCAL_TZ).date() if m.group(4) else dt.date()


def api_receives(tok, until_iso):
    out, page, corrections = [], 0, 0
    while True:
        r = post("purchaseorders/getReceivesHistory", {
            **tok, "ReceivedAfterDateTimeUTC": RECEIVING_HISTORY_START,
            "ReceivedBeforeDateTimeUTC": until_iso, "PageNumber": page, "PageSize": 10000})
        rec, cor = r.get("Receives") or [], r.get("Corrections") or []
        corrections += len(cor)
        log(f"  receiving page {page}: {len(rec)} receipts, {len(cor)} corrections")
        for x in rec:
            out.append((x.get("SKU") or "", utc_to_local_day(x.get("ReceivedDate") or x.get("ReceiptDate")),
                        x.get("Quantity")))
        if len(rec) + len(cor) < 10000:
            return out, corrections
        page += 1


# ─────────────────────────────── exported CSV files ───────────────────────────────
def _norm(h):
    return re.sub(r"[^a-z0-9]", "", str(h).lower())


def _col(header, names):
    h = [_norm(x) for x in header]
    for n in names:
        if n in h:
            return h.index(n)
    return -1


def _read_csv(path):
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as f:
        return [r for r in csv.reader(f) if any(c.strip() for c in r)]


def file_warehouse_onhand(path, code):
    """InventoryQuantitiesByWarehouse export -> {sku: qty in that warehouse column}."""
    rows = _read_csv(path)
    h = rows[0]
    i, j = _col(h, ["sku"]), _col(h, [_norm(code)])
    if i < 0 or j < 0:
        raise SystemExit(f"{path} needs SKU and {code} columns.")
    return {r[i].strip(): to_num(r[j]) or 0 for r in rows[1:] if len(r) > max(i, j)}


def _parse_local_day(s):
    s = str(s).strip()
    m = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        return datetime(int(m[1]), int(m[2]), int(m[3])).date()
    m = re.match(r"(\d{1,2})/(\d{1,2})/(\d{2,4})", s)
    if m:
        y = int(m[3]) + (2000 if int(m[3]) < 100 else 0)
        return datetime(y, int(m[1]), int(m[2])).date()
    return None


def file_products(path):
    rows = _read_csv(path)
    h = rows[0]
    i = {"sku": _col(h, ["sku"]), "cost": _col(h, ["cost", "unitcost", "averagecost", "avgcost"]),
         "sup": _col(h, ["primarysupplier", "supplier", "vendor"]),
         "cls": _col(h, ["classification", "class", "category"]),
         "qty": _col(h, ["quantityavailable", "qtyavailable", "available", "quantity", "qty"])}
    miss = [k for k in ("sku", "cost", "qty") if i[k] < 0]
    if miss:
        raise SystemExit(f"{path} is missing columns for {miss}. Found: {h}")
    g = lambda r, k: r[i[k]] if 0 <= i[k] < len(r) else ""
    return [{"sku": g(r, "sku"), "cost": g(r, "cost"), "supplier": g(r, "sup"),
             "classification": g(r, "cls"), "qty": g(r, "qty")} for r in rows[1:]]


def file_receives(path):
    rows = _read_csv(path)
    h = rows[0]
    i = {"t": _col(h, ["timestamp", "receiveddate", "datereceived", "date", "received"]), "sku": _col(h, ["sku"]),
         "q": _col(h, ["receivedquantity", "qtyreceived", "quantityreceived", "quantity", "qty"])}
    miss = [k for k in i if i[k] < 0]
    if miss:
        raise SystemExit(f"{path} is missing columns for {miss}. Found: {h}")
    return [(r[i["sku"]], _parse_local_day(r[i["t"]]), r[i["q"]]) for r in rows[1:] if len(r) > max(i.values())]


# ─────────────────────────────── FIFO aging ───────────────────────────────
def to_num(v):
    try:
        return float(str(v).replace("$", "").replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def r2(x):
    return round(x + 1e-9, 2)


def compute_aging(products, receives, as_of):
    recs, bad_dates, used = {}, 0, 0
    for sku, day, q in receives:
        q = to_num(q)
        if not q or q <= 0:
            continue
        if day is None:
            bad_dates += 1
            continue
        if day > as_of:
            continue
        sku = str(sku or "").strip()
        if not sku:
            continue
        used += 1
        recs.setdefault(sku, []).append(((as_of - day).days, q))
    for a in recs.values():
        a.sort(key=lambda x: x[0])                      # newest receipt first

    demo_re = re.compile(EXCLUDE_CLASS_PATTERN, re.I) if EXCLUDE_CLASS_PATTERN else None
    sku_re = re.compile(EXCLUDE_SKU_PATTERN, re.I) if EXCLUDE_SKU_PATTERN else None
    out, seen, dupes, demo, skipped = [], set(), 0, 0, 0
    for p in products:
        sku = str(p["sku"] or "").strip()
        if not sku:
            continue
        if sku_re and sku_re.search(sku):
            skipped += 1
            continue
        qty = to_num(p["qty"])
        if not qty or qty <= 0:
            continue
        cls = str(p["classification"] or "").strip()
        if demo_re and demo_re.search(cls):
            demo += 1
            continue
        if sku in seen:
            dupes += 1
            continue
        seen.add(sku)
        c = to_num(p["cost"]) or 0.0
        u = [0.0] * 5
        need, oldest, wsum, wq = qty, None, 0.0, 0.0
        arr = recs.get(sku)
        for age, q in arr or []:
            if need <= 0:
                break
            take = min(q, need)
            u[0 if age <= 30 else 1 if age <= 90 else 2 if age <= 180 else 3 if age <= 365 else 4] += take
            oldest = age if oldest is None else max(oldest, age)
            wsum += age * take
            wq += take
            need -= take
        u[4] += need
        row = {"sku": sku, "supplier": str(p["supplier"] or "").strip(), "classification": cls,
               "qty_available": qty, "unit_cost": r2(c), "total_value": r2(qty * c),
               "oldest_unit_age_days": "" if oldest is None else oldest,
               "avg_unit_age_days": int(math.floor(wsum / wq + 0.5)) if wq else "",   # half-up, like the old page
               "days_since_last_receipt": arr[0][0] if arr else "", "units_without_receipt_history": need}
        for j, b in enumerate(BUCKETS):
            row[f"units_{b}"] = u[j]
            row[f"value_{b}"] = r2(u[j] * c)
        row["aged_value_91_plus"] = r2(row["value_91_180"] + row["value_181_365"] + row["value_366_plus"])
        out.append(row)
    if not out:
        raise SystemExit("No SKUs with quantity available were found; nothing written.")
    out.sort(key=lambda r: -r["aged_value_91_plus"])
    stats = {"productRows": len(products), "receivingRows": len(receives), "receiptsUsed": used,
             "badDates": bad_dates, "duplicateSkus": dupes, "demoRows": demo, "excludedSkuRows": skipped, "skusInStock": len(out)}
    return out, stats


def fmt(v):
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


# ─────────────────────────────── outputs ───────────────────────────────
def goal_value_from_warehouse(products, onhand):
    """Σ warehouse on-hand × cost, same demo / supplier exclusions, one row per SKU."""
    demo_re = re.compile(EXCLUDE_CLASS_PATTERN, re.I) if EXCLUDE_CLASS_PATTERN else None
    excl = {s.upper() for s in GOAL_EXCLUDE_SUPPLIERS}
    sku_re = re.compile(EXCLUDE_SKU_PATTERN, re.I) if EXCLUDE_SKU_PATTERN else None
    total, seen = 0.0, set()
    for p in products:
        sku = str(p["sku"] or "").strip()
        if not sku or sku in seen or (sku_re and sku_re.search(sku)):
            continue
        seen.add(sku)
        if demo_re and demo_re.search(str(p["classification"] or "")):
            continue
        if str(p["supplier"] or "").strip().upper() in excl:
            continue
        q = onhand.get(sku, 0)
        if q > 0:
            total += q * (to_num(p["cost"]) or 0)
    return total


def write_outputs(rows, stats, as_of, source, goal_value=None):
    os.makedirs(os.path.join(ROOT, "data"), exist_ok=True)
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(COLS)
    for r in rows:
        w.writerow([fmt(r[c]) for c in COLS])
    with open(os.path.join(ROOT, "data", "aging.csv"), "w", newline="") as f:
        f.write(buf.getvalue())

    total = sum(r["total_value"] for r in rows)
    healthy = sum(r["value_0_30"] + r["value_31_90"] for r in rows)
    v366 = sum(r["value_366_plus"] for r in rows)
    excl = {s.upper() for s in GOAL_EXCLUDE_SUPPLIERS}
    if goal_value is None:
        goal_value = sum(r["total_value"] for r in rows if r["supplier"].upper() not in excl)
    meta = {"asOf": as_of.isoformat(), "updatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "source": source, "qtyField": QTY_FIELD, "goalWarehouse": GOAL_WAREHOUSE, "excludedSkuPattern": EXCLUDE_SKU_PATTERN, "goalExcludedSuppliers": sorted(excl),
            "totalValue": round(total, 2), "goalValue": round(goal_value, 2), **stats}
    with open(os.path.join(ROOT, "data", "aging-meta.json"), "w") as f:
        json.dump(meta, f, indent=1)

    path = os.path.join(ROOT, "inventory-values.csv")
    existing = {}
    if os.path.exists(path):
        with open(path, newline="", encoding="utf-8-sig") as f:
            rd = csv.reader(f)
            hdr = [h.strip() for h in next(rd, [])]
            for r in rd:
                if r and re.match(r"^\d{4}-\d{2}-\d{2}$", r[0].strip()):
                    existing[r[0].strip()] = dict(zip(hdr, r))
    existing[as_of.isoformat()] = {"date": as_of.isoformat(), "inventory_value": f"{goal_value:.2f}",
                                   "total_value": f"{total:.2f}", "healthy_value": f"{healthy:.2f}",
                                   "unhealthy_value": f"{total - healthy:.2f}", "value_366_plus": f"{v366:.2f}",
                                   "skus_in_stock": str(len(rows))}
    with open(path, "w", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(VALUE_COLS)
        for d in sorted(existing):
            w.writerow([existing[d].get(c, "") for c in VALUE_COLS])
    log(f"As of {as_of}: {len(rows):,} SKUs in stock · total ${total:,.0f} · healthy {healthy/total:.1%} · "
        f"goal-tracking value ${goal_value:,.0f} ({GOAL_WAREHOUSE or QTY_FIELD}; excludes {', '.join(sorted(excl)) or 'nothing'})")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--product-csv", help="use an exported product file instead of the API")
    ap.add_argument("--receiving-csv", help="use an exported Receiving History file instead of the API")
    ap.add_argument("--warehouse-csv", help="InventoryQuantitiesByWarehouse export, for the goal-tracking value")
    ap.add_argument("--as-of", help="YYYY-MM-DD (default: today in warehouse time)")
    a = ap.parse_args()
    as_of = datetime.strptime(a.as_of, "%Y-%m-%d").date() if a.as_of else datetime.now(LOCAL_TZ).date()

    if a.product_csv or a.receiving_csv:
        if not (a.product_csv and a.receiving_csv):
            raise SystemExit("Give both --product-csv and --receiving-csv.")
        products, receives = file_products(a.product_csv), file_receives(a.receiving_csv)
        corrections = 0
        onhand = file_warehouse_onhand(a.warehouse_csv, GOAL_WAREHOUSE) if (GOAL_WAREHOUSE and a.warehouse_csv) else None
        source = f"files: {os.path.basename(a.product_csv)} + {os.path.basename(a.receiving_csv)}"
    else:
        tok = get_tokens()
        log("Pulling products from SkuVault…")
        products = api_products(tok)
        log("Pulling receiving history from SkuVault…")
        until = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%dT00:00:00.0000000Z")
        receives, corrections = api_receives(tok, until)
        onhand = None
        if GOAL_WAREHOUSE:
            log(f"Pulling {GOAL_WAREHOUSE} on-hand quantities…")
            onhand = api_warehouse_onhand(tok, GOAL_WAREHOUSE)
        source = "SkuVault API"
    rows, stats = compute_aging(products, receives, as_of)
    stats["receivingCorrections"] = corrections
    goal_value = goal_value_from_warehouse(products, onhand) if onhand is not None else None
    write_outputs(rows, stats, as_of, source, goal_value)


if __name__ == "__main__":
    main()
