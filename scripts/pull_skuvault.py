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
  4. Open purchase orders: units ordered but not yet received to the warehouse × PO cost.
  5. Writes:
       data/aging.csv          - one row per SKU in stock (feeds the Inventory Health tab)
       data/aging-meta.json    - as-of date and run stats
       data/open-pos.csv       - open purchase orders, one row per PO
       data/finance-week.json  - POs created the previous Sunday-Saturday, by inventory/3PL,
                                 supplier and product type (Finance tab + weekly email)
       inventory-values.csv    - one row per week (feeds the Goals tab): cash tied up =
                                 available inventory value + open PO value. Re-running on the same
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

# Open purchase orders are added to the goal-tracking value ("cash tied up"): money already
# committed on POs counts as spent whatever the NET terms. Open units per line =
# ordered − ordered to 3PL − received to warehouse (3PL lines ship straight to customers).
OPEN_PO_STATUSES = {"NoneReceived", "PartiallyReceived"}
INCLUDE_UNSENT_POS = False      # True = also count POs whose sent status is "NotSent"
# PO numbers matching this are placeholders for future production runs (no contract
# obligation, may be cancelled) and are left out of cash tied up. Case-insensitive.
EXCLUDE_PO_PATTERN = r"PREBOOK[\s_-]*2"

# Finance "previous week orders" (Finance tab + weekly email): every PO created Sunday-Saturday of
# the week before the run, at ordered quantity × PO cost, split into inventory vs 3PL (drop-ship).
# Left out: cancelled POs, PREBOOK2 placeholders (EXCLUDE_PO_PATTERN), and POs marked "Not sent"
# that have nothing received yet (completed POs that were never "sent" in SkuVault still count).
FINANCE_EXCLUDE_STATUSES = {"Cancelled"}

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
VALUE_COLS = ["date", "inventory_value", "available_value", "open_po_value", "total_value", "healthy_value",
              "unhealthy_value", "value_366_plus", "skus_in_stock", "open_pos"]
PO_COLS = ["po_number", "supplier", "status", "sent_status", "created", "arrival_due", "lines", "open_units", "open_value"]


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


def api_open_po_lines(tok, status=None, modified_after=None):
    """Line items of every PO that isn't completed (SkuVault's default), with product detail.
    status="Completed" + modified_after (UTC ISO) fetches recently completed POs instead."""
    out, page = [], 0
    extra = {}
    if status:
        extra["Status"] = status
    if modified_after:
        extra["ModifiedAfterDateTimeUtc"] = modified_after
    while True:
        r = post("purchaseorders/getPOs", {**tok, **extra, "IncludeProducts": True, "PageNumber": page})
        pos = r.get("PurchaseOrders") or []
        log(f"  purchase orders page {page}: {len(pos)}")
        for po in pos:
            for li in po.get("LineItems") or []:
                out.append({"po": po.get("PoNumber") or "", "status": po.get("Status") or "",
                            "sent": po.get("SentStatus") or "", "supplier": po.get("SupplierName") or "",
                            "created": _iso(utc_to_local_day(po.get("CreatedDate"))), "due": str(po.get("ArrivalDueDate") or "")[:10],
                            "sku": li.get("SKU") or "", "qty": li.get("Quantity"), "qty3pl": li.get("QuantityTo3PL"),
                            "received": li.get("ReceivedQuantity"), "cost": li.get("Cost"), "class": ""})
        if len(pos) < 10000:
            return out
        page += 1


def _iso(d):
    return d.isoformat() if d else ""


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


def file_open_po_lines(path):
    """SkuVault PO Details export -> the same line dicts as the API."""
    rows = _read_csv(path)
    h = rows[0]
    c = {k: _col(h, n) for k, n in {
        "po": ["po"], "status": ["postatus"], "sent": ["posentstatus"], "supplier": ["supplier"],
        "created": ["datetimecreated"], "due": ["arrivalduedate"], "sku": ["sku"], "cost": ["itemcost"],
        "qty": ["orderedquantity"], "qty3pl": ["orderedquantityto3pl"], "received": ["quantityreceivedtowarehouse"],
        "class": ["classification"]}.items()}
    miss = [k for k in ("po", "status", "sku", "cost", "qty", "received") if c[k] < 0]
    if miss:
        raise SystemExit(f"{path} is missing columns for {miss}. Found: {h}")
    g = lambda r, k: r[c[k]] if 0 <= c[k] < len(r) else ""
    out = []
    for r in rows[1:]:
        d = {k: g(r, k) for k in c}
        for k in ("created", "due"):
            day = _parse_local_day(d[k])
            d[k] = day.isoformat() if day else ""
        out.append(d)
    return out


def summarize_open_pos(lines):
    """-> (open PO dollars, per-PO summary rows). Uses the same SKU exclusions as the rest."""
    sku_re = re.compile(EXCLUDE_SKU_PATTERN, re.I) if EXCLUDE_SKU_PATTERN else None
    po_re = re.compile(EXCLUDE_PO_PATTERN, re.I) if EXCLUDE_PO_PATTERN else None
    pos = {}
    for li in lines:
        if li["status"] not in OPEN_PO_STATUSES:
            continue
        if not INCLUDE_UNSENT_POS and str(li["sent"]).lower() == "notsent":
            continue
        if po_re and po_re.search(str(li["po"] or "")):
            continue
        sku = str(li["sku"] or "").strip()
        if not sku or (sku_re and sku_re.search(sku)):
            continue
        open_units = (to_num(li["qty"]) or 0) - (to_num(li["qty3pl"]) or 0) - (to_num(li["received"]) or 0)
        if open_units <= 0:
            continue
        v = open_units * (to_num(li["cost"]) or 0)
        p = pos.setdefault(li["po"], {"po_number": li["po"], "supplier": li["supplier"], "status": li["status"],
                                      "sent_status": li["sent"], "created": li["created"], "arrival_due": li["due"],
                                      "lines": 0, "open_units": 0.0, "open_value": 0.0})
        p["lines"] += 1
        p["open_units"] += open_units
        p["open_value"] += v
    rows = sorted(pos.values(), key=lambda x: -x["open_value"])
    for r in rows:
        r["open_value"] = r2(r["open_value"])
    return sum(r["open_value"] for r in rows), rows


def finance_week(as_of):
    """The Sunday-Saturday week before the run: run on Mon Feb 15 2027 -> Feb 7-13."""
    end = as_of - timedelta(days=((as_of.weekday() - 5) % 7) or 7)
    return end - timedelta(days=6), end


def summarize_finance_week(lines, products, start, end):
    """POs created start..end (warehouse-local days) at ordered qty × PO cost. All three breakdowns
    are built from the same cent-rounded line values, so their totals always match."""
    po_re = re.compile(EXCLUDE_PO_PATTERN, re.I) if EXCLUDE_PO_PATTERN else None
    cls = {}
    for p in products:
        cls.setdefault(str(p["sku"] or "").strip().upper(), str(p["classification"] or "").strip())
    pos, sup, typ, skipped = {}, {}, {}, {}
    for li in lines:
        day = _parse_local_day(li["created"]) if li["created"] else None
        if not day or not (start <= day <= end):
            continue
        reason = None
        if li["status"] in FINANCE_EXCLUDE_STATUSES:
            reason = "Cancelled"
        elif po_re and po_re.search(str(li["po"] or "")):
            reason = "PREBOOK2 placeholder"
        elif li["status"] == "NoneReceived" and str(li["sent"]).lower() == "notsent":
            reason = "Not sent"
        qty, q3 = to_num(li["qty"]) or 0, to_num(li["qty3pl"]) or 0
        cost = to_num(li["cost"]) or 0
        tpl_c = round(q3 * cost * 100)
        inv_c = round(qty * cost * 100) - tpl_c
        if reason:
            x = skipped.setdefault(reason, {"reason": reason, "pos": set(), "total": 0})
            x["pos"].add(li["po"]); x["total"] += inv_c + tpl_c
            continue
        sku = str(li["sku"] or "").strip()
        t = (li.get("class") or cls.get(sku.upper()) or "Unclassified").strip().upper() or "UNCLASSIFIED"
        s_name = str(li["supplier"] or "").strip() or "(no supplier)"
        for bucket, k in ((sup, s_name), (typ, t)):
            b = bucket.setdefault(k, {"name": k, "inventory": 0, "tpl": 0, "lines": 0})
            b["inventory"] += inv_c; b["tpl"] += tpl_c; b["lines"] += 1
        p = pos.setdefault(li["po"], {"po": li["po"], "supplier": s_name, "created": day.isoformat(),
                                      "status": li["status"], "sent": li["sent"], "inventory": 0, "tpl": 0, "lines": 0})
        p["inventory"] += inv_c; p["tpl"] += tpl_c; p["lines"] += 1

    def fin(rows):
        out = []
        for r in rows.values():
            r = dict(r)
            r["total"] = (r["inventory"] + r["tpl"]) / 100
            r["inventory"] /= 100; r["tpl"] /= 100
            out.append(r)
        return sorted(out, key=lambda r: (-r["total"], r["name"] if "name" in r else r["po"]))
    inv = sum(r["inventory"] for r in pos.values()) / 100
    tpl = sum(r["tpl"] for r in pos.values()) / 100
    return {"weekStart": start.isoformat(), "weekEnd": end.isoformat(),
            "inventory": inv, "tpl": tpl, "total": round(inv + tpl, 2), "poCount": len(pos),
            "suppliers": fin(sup), "types": fin(typ), "pos": fin(pos),
            "excluded": [{"reason": x["reason"], "pos": len(x["pos"]), "total": x["total"] / 100}
                         for x in sorted(skipped.values(), key=lambda x: -x["total"])]}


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


def write_outputs(rows, stats, as_of, source, goal_value=None, open_po_value=0.0, po_rows=(), finance=None):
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
    available_value = goal_value
    goal_value = available_value + open_po_value          # cash tied up
    with open(os.path.join(ROOT, "data", "open-pos.csv"), "w", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(PO_COLS)
        for r in po_rows:
            w.writerow([fmt(r[c]) for c in PO_COLS])
    meta = {"asOf": as_of.isoformat(), "updatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "source": source, "qtyField": QTY_FIELD, "goalWarehouse": GOAL_WAREHOUSE, "excludedSkuPattern": EXCLUDE_SKU_PATTERN, "goalExcludedSuppliers": sorted(excl),
            "totalValue": round(total, 2), "availableValue": round(available_value, 2),
            "openPoValue": round(open_po_value, 2), "openPoCount": len(po_rows),
            "openPoStatuses": sorted(OPEN_PO_STATUSES), "includeUnsentPos": INCLUDE_UNSENT_POS, "excludedPoPattern": EXCLUDE_PO_PATTERN,
            "goalValue": round(goal_value, 2), **stats}
    with open(os.path.join(ROOT, "data", "aging-meta.json"), "w") as f:
        json.dump(meta, f, indent=1)
    if finance is not None:
        finance = {"asOf": as_of.isoformat(), "updatedAt": meta["updatedAt"], "source": source, **finance}
        with open(os.path.join(ROOT, "data", "finance-week.json"), "w") as f:
            json.dump(finance, f, indent=1)
        log(f"Finance week {finance['weekStart']}..{finance['weekEnd']}: {finance['poCount']} POs "
            f"${finance['total']:,.2f} (inventory ${finance['inventory']:,.2f} + 3PL ${finance['tpl']:,.2f})")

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
                                   "available_value": f"{available_value:.2f}", "open_po_value": f"{open_po_value:.2f}",
                                   "open_pos": str(len(po_rows)),
                                   "total_value": f"{total:.2f}", "healthy_value": f"{healthy:.2f}",
                                   "unhealthy_value": f"{total - healthy:.2f}", "value_366_plus": f"{v366:.2f}",
                                   "skus_in_stock": str(len(rows))}
    with open(path, "w", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(VALUE_COLS)
        for d in sorted(existing):
            w.writerow([existing[d].get(c, "") for c in VALUE_COLS])
    log(f"As of {as_of}: {len(rows):,} SKUs in stock · total ${total:,.0f} · healthy {healthy/total:.1%} · "
        f"cash tied up ${goal_value:,.0f} = available ${available_value:,.0f} + {len(po_rows)} open POs ${open_po_value:,.0f} ({GOAL_WAREHOUSE or QTY_FIELD}; excludes {', '.join(sorted(excl)) or 'nothing'})")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--product-csv", help="use an exported product file instead of the API")
    ap.add_argument("--receiving-csv", help="use an exported Receiving History file instead of the API")
    ap.add_argument("--warehouse-csv", help="InventoryQuantitiesByWarehouse export, for the goal-tracking value")
    ap.add_argument("--po-csv", help="PO Details export, for open purchase orders (file mode)")
    ap.add_argument("--as-of", help="YYYY-MM-DD (default: today in warehouse time)")
    a = ap.parse_args()
    as_of = datetime.strptime(a.as_of, "%Y-%m-%d").date() if a.as_of else datetime.now(LOCAL_TZ).date()

    if a.product_csv or a.receiving_csv:
        if not (a.product_csv and a.receiving_csv):
            raise SystemExit("Give both --product-csv and --receiving-csv.")
        products, receives = file_products(a.product_csv), file_receives(a.receiving_csv)
        corrections = 0
        onhand = file_warehouse_onhand(a.warehouse_csv, GOAL_WAREHOUSE) if (GOAL_WAREHOUSE and a.warehouse_csv) else None
        po_lines = file_open_po_lines(a.po_csv) if a.po_csv else []
        fin_lines = po_lines
        if not a.po_csv:
            log("No --po-csv given: open purchase orders count as $0.")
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
        log("Pulling open purchase orders…")
        po_lines = api_open_po_lines(tok)
        wk_start, _ = finance_week(as_of)
        since = datetime(wk_start.year, wk_start.month, wk_start.day, tzinfo=LOCAL_TZ).astimezone(timezone.utc)
        log("Pulling purchase orders completed since the start of last week…")
        fin_lines = po_lines + api_open_po_lines(tok, "Completed", since.strftime("%Y-%m-%dT%H:%M:%S.0000000Z"))
        source = "SkuVault API"
    rows, stats = compute_aging(products, receives, as_of)
    stats["receivingCorrections"] = corrections
    goal_value = goal_value_from_warehouse(products, onhand) if onhand is not None else None
    open_po_value, po_rows = summarize_open_pos(po_lines)
    start, end = finance_week(as_of)
    finance = summarize_finance_week(fin_lines, products, start, end) if (fin_lines or not a.product_csv) else None
    write_outputs(rows, stats, as_of, source, goal_value, open_po_value, po_rows, finance)


if __name__ == "__main__":
    main()
