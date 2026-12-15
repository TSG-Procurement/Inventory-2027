#!/usr/bin/env python3
"""
Weekly email snapshots of the three dashboard tabs, sent after the Monday SkuVault pull.

  finance  Finance Prev Week Orders: POs created last Sunday-Saturday by inventory vs 3PL, supplier
           and product type (data/finance-week.json). CSV attached.
  goals    Goals & Buying: cash tied up (available inventory + open POs) vs this month's goal band,
           this week's buy recommendation, the 2027 month-by-month picture and the largest open POs.
           Uses the same plan numbers and default settings as index.html (read from that file).
  health   Inventory Health: aging buckets, healthy vs unhealthy, by classification / supplier and
           the largest aged positions (data/aging.csv). Full SKU list attached.

Each report goes to its own recipient list. Leave a list empty and that report is not sent.
Settings (GitHub: Settings -> Secrets and variables -> Actions; recipients can be variables or secrets):
  FINANCE_EMAIL_TO, GOALS_EMAIL_TO, HEALTH_EMAIL_TO   comma-separated recipients per report
  FINANCE_EMAIL_CC, GOALS_EMAIL_CC, HEALTH_EMAIL_CC   optional
  SMTP_HOST, SMTP_PORT (587 STARTTLS default, or 465 SSL), SMTP_USER, SMTP_PASSWORD
  EMAIL_FROM                                          optional, defaults to SMTP_USER
  DASHBOARD_URL                                       optional, the dashboard's address

Preview without sending (writes one HTML file per report into a folder):
  python scripts/send_email_reports.py --preview previews/
Only the Python standard library is used.
"""
import argparse, csv, html, io, json, math, os, re, smtplib, ssl
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_URL = "https://tsg-procurement.github.io/Inventory-2027/"
AZ = timezone(timedelta(hours=-7))
e = html.escape
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
          "October", "November", "December"]

# ───────────────────────────── formatting helpers ─────────────────────────────
def m2(x):
    return ("-$" if x < 0 else "$") + f"{abs(x):,.2f}"


def m0(x):
    return ("-$" if x < 0 else "$") + f"{abs(x):,.0f}"


def fd(n):
    """Short dollars, same as the dashboard: $1.94M, $486K, $950."""
    a, s = abs(n), "-" if n < 0 else ""
    if a >= 1e6:
        return f"{s}${a / 1e6:.2f}M"
    if a >= 1000:
        return f"{s}${round(a / 1000):,}K"
    return f"{s}${round(a):,}"


def pc(x):
    return f"{x * 100:.1f}%"


def nice_day(iso):
    d = date.fromisoformat(iso)
    return f"{d.strftime('%a')} {d.strftime('%b')} {d.day}, {d.year}"


TH = "padding:6px 10px;border-bottom:2px solid #1f2937;text-align:{a};font-size:12px;color:#374151;white-space:nowrap;"
TD = "padding:5px 10px;border-bottom:1px solid #e5e7eb;text-align:{a};font-size:13px;"
TF = "padding:6px 10px;border-top:2px solid #1f2937;text-align:{a};font-size:13px;font-weight:700;"


def table(title, heads, rows, total_row=None, note=None, raw_cols=()):
    """Email-safe table. Column 0 left-aligned, the rest right-aligned; raw_cols hold trusted HTML."""
    al = lambda i: "left" if i == 0 else "right"
    cell = lambda i, c: c if i in raw_cols else e(str(c))
    h = "".join(f'<th style="{TH.format(a=al(i))}">{e(x)}</th>' for i, x in enumerate(heads))
    td = lambda i: TD.format(a=al(i)) + ("" if i == 0 else "white-space:nowrap;")
    b = "".join("<tr>" + "".join(f'<td style="{td(i)}">{cell(i, c)}</td>' for i, c in enumerate(r)) + "</tr>"
                for r in rows)
    t = ("<tr>" + "".join(f'<td style="{TF.format(a=al(i))}">{e(str(c))}</td>' for i, c in enumerate(total_row)) + "</tr>"
         if total_row else "")
    n = f'<p style="font-size:12px;color:#6b7280;margin:6px 0 0;">{e(note)}</p>' if note else ""
    return (f'<h3 style="font:600 15px Arial,sans-serif;margin:24px 0 8px;color:#111827;">{e(title)}</h3>'
            f'<table cellspacing="0" cellpadding="0" style="border-collapse:collapse;font-family:Arial,sans-serif;'
            f'width:100%;max-width:680px;">{h}{b}{t}</table>{n}')


def kpis(items):
    cells = "".join(
        f'<td style="padding:10px 14px;background:#f3f4f6;border-radius:6px;font-family:Arial,sans-serif;vertical-align:top;">'
        f'<div style="font-size:11px;color:#6b7280;text-transform:uppercase;">{e(label)}</div>'
        f'<div style="font-size:20px;font-weight:700;color:{color or "#111827"};">{e(val)}</div>'
        f'<div style="font-size:11px;color:#6b7280;">{e(sub or "")}</div></td>'
        for label, val, sub, color in items)
    return f'<table cellspacing="8" cellpadding="0" style="border-collapse:separate;margin-left:-8px;"><tr>{cells}</tr></table>'


def bar(segments, width_px=160):
    """Horizontal stacked bar from [(fraction 0-1, color)], drawn with table cells (works in Outlook)."""
    tds = "".join(f'<td style="background:{c};width:{max(1, round(f * width_px))}px;height:10px;font-size:0;line-height:0;">&nbsp;</td>'
                  for f, c in segments if f > 0)
    rest = width_px - sum(max(1, round(f * width_px)) for f, _ in segments if f > 0)
    if rest > 0:
        tds += f'<td style="width:{rest}px;font-size:0;line-height:0;">&nbsp;</td>'
    return f'<table cellspacing="0" cellpadding="0" style="border-collapse:collapse;display:inline-table;"><tr>{tds}</tr></table>'


def wrap(intro, sub, inner, url, url_label):
    link = f'<p style="font-size:13px;margin:20px 0 0;"><a href="{e(url)}" style="color:#047857;">{e(url_label)}</a></p>' if url else ""
    return (f'<div style="font-family:Arial,sans-serif;color:#111827;max-width:700px;">'
            f'<p style="font-size:14px;margin:0 0 4px;">{intro}</p>'
            f'<p style="font-size:12px;color:#6b7280;margin:0 0 14px;">{e(sub)}</p>{inner}{link}</div>')


def read_json(name):
    p = os.path.join(ROOT, "data", name)
    if not os.path.exists(p):
        return None
    with open(p) as f:
        return json.load(f)


def read_csv(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def num(v):
    try:
        return float(str(v).replace(",", "").replace("$", "")) if str(v).strip() != "" else None
    except ValueError:
        return None


# ───────────────────────────── 1. Finance ─────────────────────────────
def build_finance(url):
    f = read_json("finance-week.json")
    if not f:
        return None
    week = f"{nice_day(f['weekStart'])} – {nice_day(f['weekEnd'])}"
    ws, we = date.fromisoformat(f["weekStart"]), date.fromisoformat(f["weekEnd"])
    subject = f"PO orders {ws.strftime('%b')} {ws.day}–{we.strftime('%b')} {we.day}, {we.year}: {m2(f['total'])}"
    pct = lambda x: f"{x / f['total'] * 100:.1f}%" if f["total"] else "—"
    tot3 = ["Total", m2(f["inventory"]), m2(f["tpl"]), m2(f["total"])]
    three = lambda rows: [[r["name"], m2(r["inventory"]), m2(r["tpl"]), m2(r["total"])] for r in rows]
    excluded = "; ".join(f"{x['reason']}: {x['pos']} PO{'s' if x['pos'] != 1 else ''}, {m2(x['total'])}"
                         for x in f.get("excluded") or [])
    inner = (kpis([("Total ordered", m2(f["total"]), "", None), ("Inventory", m2(f["inventory"]), pct(f["inventory"]), None),
                   ("3PL", m2(f["tpl"]), pct(f["tpl"]), None), ("POs", str(f["poCount"]), f"{len(f['suppliers'])} suppliers", None)])
             + table("1. Inventory vs 3PL", ["Type", "Cost", "Share"],
                     [["Inventory (ships to our warehouse)", m2(f["inventory"]), pct(f["inventory"])],
                      ["3PL (ships direct to customer)", m2(f["tpl"]), pct(f["tpl"])]],
                     ["Total", m2(f["total"]), "100.0%" if f["total"] else "—"])
             + table("2. By supplier", ["Supplier", "Inventory", "3PL", "Total"], three(f["suppliers"]), tot3)
             + table("3. By product type", ["Product type", "Inventory", "3PL", "Total"], three(f["types"]), tot3)
             + f'<p style="font-size:12px;color:#6b7280;margin:20px 0 0;line-height:1.5;">Cost = ordered quantity × PO cost '
               f'for every PO created in the week, received or not. 3PL = quantity ordered to 3PL. '
               f'{("Left out: " + e(excluded) + ". ") if excluded else ""}The attached CSV has these tables and the list of POs.</p>')
    body = wrap(f"Purchase orders created <b>{e(week)}</b>", f"True Spec Golf + Fairway Jockey · SkuVault data as of {f['asOf']}",
                inner, url + "#finance" if url else "", "Open the Finance tab")
    text = [f"Purchase orders created {week}", f"Total ordered: {m2(f['total'])} on {f['poCount']} POs",
            f"  Inventory: {m2(f['inventory'])}", f"  3PL:       {m2(f['tpl'])}", "", "By supplier:"]
    text += [f"  {r['name']}: {m2(r['total'])}" for r in f["suppliers"]] + ["", "By product type:"]
    text += [f"  {r['name']}: {m2(r['total'])}" for r in f["types"]]
    if excluded:
        text += ["", f"Left out: {excluded}."]

    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow([f"POs created {f['weekStart']} to {f['weekEnd']}"])
    w.writerow([])
    w.writerow(["Inventory vs 3PL", "Cost"])
    w.writerows([["Inventory", f"{f['inventory']:.2f}"], ["3PL", f"{f['tpl']:.2f}"], ["Total", f"{f['total']:.2f}"]])
    for title, rows in (("Supplier", f["suppliers"]), ("Product type", f["types"])):
        w.writerow([])
        w.writerow([title, "Inventory", "3PL", "Total"])
        w.writerows([[r["name"], f"{r['inventory']:.2f}", f"{r['tpl']:.2f}", f"{r['total']:.2f}"] for r in rows])
        w.writerow(["Total", f"{f['inventory']:.2f}", f"{f['tpl']:.2f}", f"{f['total']:.2f}"])
    w.writerow([])
    w.writerow(["PO", "Supplier", "Created", "Status", "Inventory", "3PL", "Total"])
    w.writerows([[r["po"], r["supplier"], r["created"], r["status"], f"{r['inventory']:.2f}", f"{r['tpl']:.2f}",
                  f"{r['total']:.2f}"] for r in f["pos"]])
    return subject, "\n".join(text), body, [(f"po-orders-{f['weekStart']}-to-{f['weekEnd']}.csv", buf.getvalue())]


# ───────────────────────────── 2. Goals & Buying ─────────────────────────────
def plan_from_dashboard():
    """Plan numbers and slider defaults, read from index.html so the email always matches the page."""
    with open(os.path.join(ROOT, "index.html"), encoding="utf-8") as f:
        s = f.read()

    def arr(name):
        m = re.search(rf"const {name}\s*=\s*\[([^\]]*)\]", s)
        if not m:
            raise SystemExit(f"index.html: could not find {name}")
        return [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", m.group(1))]

    def default(id_):
        m = re.search(rf'id="{id_}"[^>]*\bvalue="([\d.]+)"', s)
        if not m:
            raise SystemExit(f"index.html: could not find the default for #{id_}")
        return float(m.group(1))

    turns = float(re.search(r"const TURNS\s*=\s*(\d+(?:\.\d+)?)", s).group(1))
    return {"TSG": arr("TSG"), "FJ": arr("FJ"), "D2C": arr("D2C"), "MDAYS": arr("MDAYS"),
            "CAP": arr("CAP_STOPS"), "BUF": arr("BUF_STOPS"), "cover": 12 / turns,
            "cogs": default("cogsPct") / 100, "tol": default("tolerance") / 100,
            "capPct": arr("CAP_STOPS")[int(default("cashCap"))] / 100,
            "buf": arr("BUF_STOPS")[int(default("buffer"))] / 100}


def goals_math(P, m, cur_inv):
    """Same formulas as compute() in index.html, with the page's default settings and no forced POs."""
    sales = lambda i: P["TSG"][i] + P["FJ"][i]
    cogs, cover, days = P["cogs"], P["cover"], P["MDAYS"]
    base_goal = lambda i: cogs * (sales(i + 1) + (cover - 1) * sales(i + 2)) - P["D2C"][i]
    goal_for = lambda i: base_goal(i) * (1 + P["buf"])
    goal = goal_for(m)
    tol = goal * P["tol"]
    gap = goal - cur_inv
    weekly_burn = sales(m) * cogs / days[m] * 7
    week_rev = math.floor(sales(m) / days[m] * 7 / 1000 + 0.5) * 1000
    cap = week_rev * P["capPct"]
    fwd_daily = cogs * (sales(m + 1) + (cover - 1) * sales(m + 2)) / (days[m + 1] + (cover - 1) * days[m + 2])
    if gap < -tol:
        buy, mode = 0.0, "pause"
    elif gap > tol:
        raw = weekly_burn + (gap - tol)
        buy, mode = min(raw, cap), ("cap" if raw > cap else "buy")
    else:
        buy, mode = min(weekly_burn, cap), "replenish"
    return {"goal": goal, "lo": goal - tol, "hi": goal + tol, "tol": tol, "gap": gap, "burn": weekly_burn,
            "cap": cap, "weekRev": week_rev, "buy": buy, "mode": mode, "dos": cur_inv / fwd_daily,
            "goals": [goal_for(i) for i in range(12)]}


def build_goals(url, today):
    P = plan_from_dashboard()
    weeks = []
    for r in read_csv(os.path.join(ROOT, "inventory-values.csv")):
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", (r.get("date") or "").strip()):
            continue
        v = num(r.get("inventory_value"))
        if v is None:
            continue
        po = num(r.get("open_po_value")) or 0.0
        av = num(r.get("available_value"))
        weeks.append({"date": date.fromisoformat(r["date"].strip()), "value": v, "po": po,
                      "avail": av if av is not None else v - po})
    if not weeks:
        return None
    weeks.sort(key=lambda w: w["date"])
    last = weeks[-1]
    m = today.month - 1
    g = goals_math(P, m, last["value"])
    month = MONTHS[m]
    band = f"±{round(P['tol'] * 100)}%"
    if g["gap"] < -g["tol"]:
        status, color = f"Over the {month} goal by {fd(-g['gap'])}, {fd(-g['gap'] - g['tol'])} above the {band} band.", "#b45309"
        action = "Recommendation: pause discretionary buying this week and let sales draw inventory down."
    elif g["gap"] > g["tol"]:
        status, color = f"Under the {month} goal by {fd(g['gap'])}, {fd(g['gap'] - g['tol'])} below the {band} band.", "#b91c1c"
        action = (f"Recommendation: buy {fd(g['buy'])} this week (weekly COGS burn {fd(g['burn'])} plus recovery"
                  + (f", held to the {fd(g['cap'])} weekly cash cap)." if g["mode"] == "cap" else ")."))
    else:
        status, color = f"Within the {band} band of the {month} goal.", "#047857"
        action = f"Recommendation: buy {fd(g['buy'])} this week, matching the weekly COGS burn."

    # month-by-month for the plan year (average of the weekly values in each month)
    year = 2027 if today.year < 2027 else today.year
    rows = []
    maxv = max([g["goals"][i] * (1 + P["tol"]) for i in range(12)] + [w["value"] for w in weeks])
    for i in range(12):
        ws = [w for w in weeks if w["date"].year == year and w["date"].month == i + 1]
        lo, hi = g["goals"][i] * (1 - P["tol"]), g["goals"][i] * (1 + P["tol"])
        if ws:
            a = sum(w["avail"] for w in ws) / len(ws)
            p = sum(w["po"] for w in ws) / len(ws)
            t = a + p
            st = "Under" if t < lo else "Over" if t > hi else "In band"
            b = bar([(a / maxv, "#5b9cf6"), (p / maxv, "#b48cf2")])
            rows.append([MONTHS[i][:3], fd(g["goals"][i]), f"{fd(lo)} – {fd(hi)}", fd(a), fd(p), fd(t), st, b])
        else:
            rows.append([MONTHS[i][:3], fd(g["goals"][i]), f"{fd(lo)} – {fd(hi)}", "", "", "", "", ""])

    pos = read_csv(os.path.join(ROOT, "data", "open-pos.csv"))
    pos.sort(key=lambda r: -(num(r.get("open_value")) or 0))
    po_rows = [[r["po_number"], r["supplier"], r.get("arrival_due") or "", m0(num(r["open_value"]) or 0)] for r in pos[:10]]

    inner = (f'<p style="font-size:15px;font-weight:700;color:{color};margin:0 0 4px;">{e(status)}</p>'
             f'<p style="font-size:13px;margin:0 0 12px;">{e(action)}</p>'
             + kpis([("Cash tied up", fd(last["value"]), f"{fd(last['avail'])} inventory + {fd(last['po'])} POs", color),
                     (f"{month} goal", fd(g["goal"]), f"band {fd(g['lo'])} – {fd(g['hi'])}", None),
                     ("Gap to goal", ("+" if g["gap"] >= 0 else "") + fd(g["gap"]), "+ = under goal", None),
                     ("Buy this week", fd(g["buy"]), f"cash cap {fd(g['cap'])}", None),
                     ("Days of supply", f"{round(g['dos'])}d", f"burn {fd(g['burn'])}/wk", None)])
             + table(f"{year} by month: available inventory + open POs vs goal", ["Month", "Goal", "Band", "Available", "Open POs",
                     "Cash tied up", "Status", "Blue = available, purple = open POs"], rows, raw_cols=(7,),
                     note="Each month is the average of its weekly SkuVault values. Months without data are blank.")
             + (table("Largest open POs (committed)", ["PO", "Supplier", "Arrival due", "Open value"], po_rows,
                      note=f"{len(pos)} open POs worth {fd(last['po'])} in total. PREBOOK2 placeholders and POs marked "
                           f"\"Not sent\" are not counted.") if po_rows else "")
             + f'<p style="font-size:12px;color:#6b7280;margin:16px 0 0;line-height:1.5;">Dashboard default settings: '
               f'{round(P["buf"] * 100)}% safety buffer, {band} tolerance, cash cap {P["capPct"] * 100:g}% of plan weekly revenue '
               f'({fd(g["weekRev"])}), COGS {P["cogs"] * 100:g}%, no forced POs. Change them on the dashboard to test other scenarios.</p>')
    sub = f"True Spec Golf + Fairway Jockey · SkuVault data as of {last['date'].isoformat()}"
    body = wrap("<b>Goals &amp; Buying</b> weekly snapshot", sub, inner, url + "#goals" if url else "", "Open the Goals & Buying tab")
    subject = f"Goals & Buying {today.strftime('%b')} {today.day}: cash tied up {fd(last['value'])} vs {month} goal {fd(g['goal'])}"
    text = [status, action, "",
            f"Cash tied up: {fd(last['value'])} ({fd(last['avail'])} available inventory + {fd(last['po'])} open POs)",
            f"{month} goal: {fd(g['goal'])} (band {fd(g['lo'])} to {fd(g['hi'])})",
            f"Buy this week: {fd(g['buy'])}  ·  Weekly COGS burn: {fd(g['burn'])}  ·  Days of supply: {round(g['dos'])}"]
    return subject, "\n".join(text), body, []


# ───────────────────────────── 3. Inventory Health ─────────────────────────────
BUCKETS = [("0_30", "0–30 days", "Healthy", "#3ec97a"), ("31_90", "31–90 days", "Healthy", "#8fd694"),
           ("91_180", "91–180 days", "Unhealthy", "#f5c542"), ("181_365", "181–365 days", "Unhealthy", "#f08c3a"),
           ("366_plus", "366+ days", "Unhealthy", "#e05656")]


def build_health(url):
    path = os.path.join(ROOT, "data", "aging.csv")
    raw = read_csv(path)
    if not raw:
        return None
    meta = read_json("aging-meta.json") or {}
    rows = [{k: (v if k in ("sku", "supplier", "classification") else (num(v) or 0)) for k, v in r.items()} for r in raw]
    U = [sum(r[f"units_{k}"] for r in rows) for k, *_ in BUCKETS]
    V = [sum(r[f"value_{k}"] for r in rows) for k, *_ in BUCKETS]
    TU, TV = sum(U), sum(r["total_value"] for r in rows)
    hV = V[0] + V[1]
    skus366 = sum(1 for r in rows if r["units_366_plus"] > 0)
    as_of = meta.get("asOf") or ""

    # week-over-week, if the history has the health split
    hist = [r for r in read_csv(os.path.join(ROOT, "inventory-values.csv")) if num(r.get("healthy_value")) is not None]
    wow = ""
    if len(hist) >= 2:
        a, b = hist[-2], hist[-1]
        d_tot = (num(b["total_value"]) or 0) - (num(a["total_value"]) or 0)
        d_un = (num(b["unhealthy_value"]) or 0) - (num(a["unhealthy_value"]) or 0)
        wow = (f"Since {a['date']}: inventory value {'+' if d_tot >= 0 else ''}{fd(d_tot)}, "
               f"unhealthy (91+ days) {'+' if d_un >= 0 else ''}{fd(d_un)}.")

    def group(key):
        g = {}
        for r in rows:
            k = r[key] or "(none)"
            x = g.setdefault(k, [0.0, 0.0])
            x[0] += r["total_value"]
            x[1] += r["value_91_180"] + r["value_181_365"] + r["value_366_plus"]
        top = sorted(g.items(), key=lambda kv: -kv[1][1])[:10]
        return [[k, fd(v), fd(a91), pc(a91 / v) if v else "—"] for k, (v, a91) in top]

    top = sorted([r for r in rows if r["aged_value_91_plus"] > 0], key=lambda r: -r["aged_value_91_plus"])[:15]
    top_rows = [[r["sku"], r["supplier"], r["classification"], f"{r['qty_available']:,.0f}", m0(r["aged_value_91_plus"]),
                 f"{r['oldest_unit_age_days']:,.0f}" if r["oldest_unit_age_days"] else "n/a"] for r in top]
    takeaway = (f"<b>{pc(1 - hV / TV)}</b> of inventory value ({fd(TV - hV)}) has been on hand more than 90 days, and "
                f"<b>{pc(V[4] / TV)}</b> ({fd(V[4])}) is over a year old.")
    stack = bar([(v / TV, c) for v, (_, _, _, c) in zip(V, BUCKETS)], 600)
    inner = (f'<p style="font-size:14px;margin:0 0 4px;">{takeaway}</p>'
             + (f'<p style="font-size:13px;color:#374151;margin:0 0 10px;">{e(wow)}</p>' if wow else "")
             + kpis([("Inventory value", fd(TV), f"{TU:,.0f} units · {len(rows):,} SKUs", None),
                     ("Healthy 0–90d", pc(hV / TV), fd(hV), "#047857"),
                     ("Unhealthy 91+d", pc(1 - hV / TV), fd(TV - hV), "#b91c1c"),
                     ("Over 1 year", fd(V[4]), pc(V[4] / TV) + " of value", "#b91c1c"),
                     ("SKUs with 366+d units", f"{skus366:,}", f"of {len(rows):,} in stock", None)])
             + f'<div style="margin:14px 0 0;">{stack}</div>'
             + table("Aging buckets", ["Age", "Status", "Units", "% units", "Value", "% value"],
                     [[lab, st, f"{u:,.0f}", pc(u / TU), m0(v), pc(v / TV)] for (_, lab, st, _), u, v in zip(BUCKETS, U, V)],
                     ["Total", "", f"{TU:,.0f}", "100%", m0(TV), "100%"],
                     note="Age = days since each unit was received, matching stock to receipts first-in, first-out. Demo stock excluded.")
             + table("Top 10 classifications by aged value (91+ days)", ["Classification", "Value", "91+ value", "91+ %"], group("classification"))
             + table("Top 10 suppliers by aged value (91+ days)", ["Supplier", "Value", "91+ value", "91+ %"], group("supplier"))
             + table("Largest aged positions", ["SKU", "Supplier", "Classification", "Qty", "91+ value", "Oldest unit (days)"], top_rows,
                     note="The full SKU list is attached."))
    body = wrap("<b>Inventory Health</b> weekly snapshot", f"True Spec Golf + Fairway Jockey · SkuVault data as of {as_of}",
                inner, url + "#health" if url else "", "Open the Inventory Health tab")
    subject = f"Inventory Health {as_of}: {pc(hV / TV)} healthy, {fd(TV - hV)} aged 91+ days"
    text = [f"Inventory value {fd(TV)} ({len(rows):,} SKUs). Healthy {pc(hV / TV)}, unhealthy {pc(1 - hV / TV)} ({fd(TV - hV)}).",
            f"Over 1 year old: {fd(V[4])}." + (f" {wow}" if wow else "")]
    with open(path, encoding="utf-8-sig") as f:
        attach = f.read()
    return subject, "\n".join(text), body, [(f"inventory-health-{as_of}.csv", attach)]


# ───────────────────────────── sending ─────────────────────────────
REPORTS = {"finance": build_finance, "goals": build_goals, "health": build_health}


def split(v):
    return [x.strip() for x in (v or "").replace(";", ",").split(",") if x.strip()]


def send(msg_parts, to, cc):
    subject, text, body, attachments = msg_parts
    host = os.environ.get("SMTP_HOST")
    user, pw = os.environ.get("SMTP_USER"), os.environ.get("SMTP_PASSWORD")
    port = int(os.environ.get("SMTP_PORT") or 587)
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, os.environ.get("EMAIL_FROM") or user, ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg.set_content(text)
    msg.add_alternative(f"<html><head><meta charset='utf-8'></head><body>{body}</body></html>", subtype="html")
    for name, content in attachments:
        msg.add_attachment(content.encode("utf-8"), maintype="text", subtype="csv", filename=name)
    ctx = ssl.create_default_context()
    if port == 465:
        server = smtplib.SMTP_SSL(host, port, context=ctx, timeout=60)
    else:
        server = smtplib.SMTP(host, port, timeout=60)
    with server as s:
        if port != 465:
            s.starttls(context=ctx)
        if user:
            s.login(user, pw or "")
        s.send_message(msg)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--report", choices=["all", *REPORTS], default="all")
    ap.add_argument("--preview", metavar="FOLDER", help="write each email as HTML into this folder instead of sending")
    a = ap.parse_args()
    url = os.environ.get("DASHBOARD_URL", DEFAULT_URL)
    today = datetime.now(AZ).date()
    names = list(REPORTS) if a.report == "all" else [a.report]
    if not a.preview and not os.environ.get("SMTP_HOST"):
        print("Email not configured (no SMTP_HOST): nothing sent.")
        return
    failed = []
    for name in names:
        to = split(os.environ.get(f"{name.upper()}_EMAIL_TO"))
        if not a.preview and not to:
            print(f"{name}: no {name.upper()}_EMAIL_TO recipients, skipped.")
            continue
        parts = REPORTS[name](url, today) if name == "goals" else REPORTS[name](url)
        if not parts:
            print(f"{name}: no data yet, skipped.")
            continue
        if a.preview:
            os.makedirs(a.preview, exist_ok=True)
            out = os.path.join(a.preview, f"{name}-email.html")
            with open(out, "w", encoding="utf-8") as f:
                f.write(f"<!-- Subject: {e(parts[0])} -->\n<html><head><meta charset='utf-8'></head><body>{parts[2]}</body></html>")
            print(f"{name}: preview written to {out} (subject: {parts[0]})")
            continue
        try:
            send(parts, to, split(os.environ.get(f"{name.upper()}_EMAIL_CC")))
            print(f"{name}: sent '{parts[0]}' to {len(to)} recipient(s).")
        except Exception as ex:                      # keep sending the other reports
            print(f"{name}: FAILED to send: {ex}")
            failed.append(name)
    if failed:
        raise SystemExit(f"Some emails failed: {', '.join(failed)}")


if __name__ == "__main__":
    main()
