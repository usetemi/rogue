#!/usr/bin/env python3
"""Bare-bones payroll for a small salaried employer. Python standard library only.

    bin/rogue schedule     --employer KEY --year 2027
    bin/rogue plan         --employer KEY --year 2027
    bin/rogue preview      --employer KEY --pay-date 2027-01-15
    bin/rogue run          --employer KEY --pay-date 2027-01-15 --commit
    bin/rogue pay          --employer KEY --pay-date 2027-01-15
    bin/rogue liabilities  --employer KEY --year 2027
    bin/rogue report       --employer KEY --quarter 2027-Q1      (or --year 2027)
    bin/rogue selftest

The company's data lives in a "book": a private folder named by the ROGUE_BOOK environment variable.

Reads   <book>/employers.json, <book>/people/<id>.json (one file per person: pay, W-4, state form),
        tables/tax_tables_<year>.json (in this repo)
Writes  (only with --commit) <book>/runs/<employer>/<pay-date>.json, <book>/paystubs/, and dated lines in
        <book>/open_items.md. Committed runs are the ledger: year-to-date figures and reports read them.

Method  Federal income tax: IRS Pub. 15-T Worksheet 1A (percentage method for automated payroll systems).
        California income tax: EDD DE 44 Method B on annualized wages, tax prorated to the pay period.
        Texas has no income tax. Supported states: TX and CA only.
        `selftest` recomputes the paychecks listed in <book>/selftest.json and compares to the cent.
"""
from __future__ import annotations

import argparse
import calendar
import json
import os
import re
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TABLES_DIR = REPO / "tables"
D = Decimal
ZERO = D("0")
MONEY_KEYS = ["gross", "federal_income_tax", "social_security_employee", "medicare_employee", "additional_medicare",
              "state_income_tax", "state_disability", "net_pay", "social_security_employer", "medicare_employer",
              "futa", "state_unemployment", "state_training_tax"]
WAGE_KEYS = {"social_security": "social_security_wages", "futa": "futa_wages", "state_unemployment": "state_unemployment_wages"}


def die(msg: str):
    sys.exit("rogue: " + msg)


def book() -> Path:
    """The company's private data folder. Never committed: if it sits in this folder it is git-ignored."""
    where = os.environ.get("ROGUE_BOOK")
    if not where:
        die("set ROGUE_BOOK to the folder holding employers.json and people/")
    path = Path(where).expanduser().resolve()
    if not (path / "employers.json").exists():
        die(f"{path} has no employers.json")
    return path


def secrets_file() -> Path | None:
    """Optional file of NAME=value lines holding identity numbers. Kept outside the book and outside any repo."""
    where = os.environ.get("ROGUE_SECRETS")
    return Path(where).expanduser() if where else None


def money(x) -> Decimal:
    """Round half-up to whole cents. Done once, where a line item is produced."""
    return D(str(x)).quantize(D("0.01"), ROUND_HALF_UP)


def fmt(x) -> str:
    return f"${money(x):,.2f}"


def load_json(path: Path):
    return json.loads(path.read_text(), parse_float=D, parse_int=D)


# ---------------------------------------------------------------- data

def load_employer(key: str) -> dict:
    data = load_json(book() / "employers.json")
    names = [k for k in data if not k.startswith("_")]
    for name in names:
        if key == name or key in data[name].get("aliases", []):
            return dict(data[name], key=name)
    die(f"unknown employer {key!r}; known: " + ", ".join(sorted(names)))


def load_tables(year: int, assume: int | None = None) -> dict:
    """Tax tables for the pay year. Never falls back silently: wrong-year tables mean wrong paychecks."""
    use = assume or year
    path = TABLES_DIR / f"tax_tables_{use}.json"
    if not path.exists():
        die(f"no tax tables for {use} ({path.name}). Build them with `update-tables --year {use}` from the official "
            f"IRS and EDD publications. For a rough look only, add --assume-tables <year>.")
    tables = load_json(path)
    tables["_file"] = path.name
    tables["_estimate"] = bool(assume and assume != year)
    return tables


def load_employees() -> list[dict]:
    """One JSON file per person in <book>/people/ (the file name is the person's id). A single
    <book>/employees.json list is still read if there is no people folder."""
    folder = book() / "people"
    if folder.is_dir():
        people = []
        for f in sorted(folder.glob("*.json")):
            if f.name.startswith("_"):
                continue
            e = load_json(f)
            e.setdefault("id", f.stem)
            if e["id"] != f.stem:
                die(f"people/{f.name} has id {e['id']!r}; the file name and the id must match")
            people.append(e)
    else:
        people = load_json(book() / "employees.json")
    for e in people:
        if not e.get("employer"):
            die(f"{e.get('id')!r} has no employer set")
    return people


def active_employees(employer_key: str, on: date) -> list[dict]:
    out = []
    for e in load_employees():
        if e["employer"] != employer_key or not e.get("w4") or not e.get("state"):
            continue
        if e.get("status") in ("terminated", "contractor", "unpaid_leave"):
            continue
        if e.get("start_date") and date.fromisoformat(e["start_date"]) > on:
            continue
        if e.get("end_date") and date.fromisoformat(e["end_date"]) < on:
            continue
        out.append(e)
    return out


def monthly_pay(e: dict, period_end: date) -> Decimal:
    """The employee's monthly gross in effect at the end of the pay period."""
    v = (e.get("comp_schedule") or {}).get(period_end.strftime("%Y-%m"))
    if isinstance(v, (Decimal, int)):
        return D(v)
    best = None
    for ch in e.get("comp_changes", []):
        if date.fromisoformat(ch["effective"]) <= period_end and (best is None or ch["effective"] > best["effective"]):
            best = ch
    if best:
        return D(best["gross_monthly"])
    if e.get("annual_gross"):
        return D(e["annual_gross"]) / 12
    return D(e.get("gross_monthly", 0))


def ssn_last4(e: dict) -> str:
    """Last four digits from the secrets file; the full number never enters the book or a run file."""
    key, secrets = e.get("ssn_secret_key"), secrets_file()
    if key and secrets and secrets.exists():
        m = re.search(r"(?m)^\s*(?:export\s+)?" + re.escape(key) + r"\s*=\s*(.*)$", secrets.read_text())
        if m:
            digits = re.sub(r"\D", "", m.group(1))
            if len(digits) >= 4:
                return digits[-4:]
    return "????"  # no secrets file, or no entry under this employee's ssn_secret_key


# ---------------------------------------------------------------- calendar

def holidays(year: int) -> set[date]:
    """US bank holidays as observed (Saturday -> Friday, Sunday -> Monday)."""
    def nth(month, weekday, n):
        d = date(year, month, 1)
        return d + timedelta(days=(weekday - d.weekday()) % 7, weeks=n - 1)

    def last(month, weekday):
        d = date(year, month, calendar.monthrange(year, month)[1])
        return d - timedelta(days=(d.weekday() - weekday) % 7)

    out = {nth(1, 0, 3), nth(2, 0, 3), last(5, 0), nth(9, 0, 1), nth(10, 0, 2), nth(11, 3, 4)}
    for d in (date(year, 1, 1), date(year, 6, 19), date(year, 7, 4), date(year, 11, 11), date(year, 12, 25), date(year + 1, 1, 1)):
        if d.weekday() == 5:
            d -= timedelta(days=1)
        elif d.weekday() == 6:
            d += timedelta(days=1)
        out.add(d)
    return out


def shift(d: date, direction: str) -> date:
    """Move to the nearest business day, 'previous' or 'next'."""
    step = timedelta(days=-1 if direction == "previous" else 1)
    while d.weekday() >= 5 or d in holidays(d.year):
        d += step
    return d


def pay_schedule(employer: dict, year: int) -> list[dict]:
    ps = employer["pay_schedule"]
    rule = ps.get("if_not_business_day", "previous")
    out = []
    for m in range(1, 13):
        last = calendar.monthrange(year, m)[1]
        if ps["frequency"] == "semi-monthly":
            spans = [(1, 15, 15), (16, last, last)]
        elif ps["frequency"] == "monthly":
            spans = [(1, last, int(ps["pay_days"][0]))]
        else:
            die(f"pay frequency {ps['frequency']!r} is not supported (semi-monthly, monthly)")
        for a, b, pay_day in spans:
            out.append({"start": date(year, m, a), "end": date(year, m, b), "pay_date": shift(date(year, m, pay_day), rule)})
    return out


def next_month_15th(d: date) -> date:
    """Monthly federal deposit due date for a pay date (IRS Pub. 15): the 15th of the next month, next business day."""
    y, m = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    return shift(date(y, m, 15), "next")


def quarter_of(d: date) -> str:
    return f"{d.year}-Q{(d.month - 1) // 3 + 1}"


def quarter_due(q: str) -> date:
    """Last day of the month after the quarter ends, moved to the next business day."""
    m = re.fullmatch(r"(\d{4})-Q([1-4])", q)
    if not m:
        die(f"bad quarter {q!r} (want 2027-Q1)")
    y, n = int(m.group(1)), int(m.group(2))
    y2, m2 = (y + 1, 1) if n == 4 else (y, n * 3 + 1)
    return shift(date(y2, m2, calendar.monthrange(y2, m2)[1]), "next")


def annual_due(year: int) -> date:
    return shift(date(year + 1, 1, 31), "next")


# ---------------------------------------------------------------- tax math

def bracket_tax(amount: Decimal, rows: list[dict], federal: bool) -> Decimal:
    """base + rate x (amount - floor) for the row holding amount.
    Federal rows read 'at least A but less than B'; California rows read 'over A but not over B'."""
    for r in rows:
        top = r["not_over"]
        if top is None or amount < top or (amount == top and not federal):
            if federal:
                return D(r["base_tax"]) + (amount - D(r["on_amount_over"])) * D(r["rate"])
            return D(r["plus"]) + (amount - D(r["over"])) * D(r["rate"])
    die("no tax bracket matched")


def federal_income_tax(gross: Decimal, periods: int, w4: dict, tables: dict) -> Decimal:
    """IRS Pub. 15-T Worksheet 1A, 2020-or-later Form W-4."""
    if w4.get("exempt"):
        return ZERO
    if int(w4.get("form_year", 2020)) < 2020:
        die("pre-2020 Forms W-4 are not supported; get a current W-4")
    fw, fs = tables["federal_withholding"], w4["filing_status"]
    annual = gross * periods + D(w4.get("step4a_other_income", 0))                       # lines 1c-1e
    if w4.get("step2_multiple_jobs"):
        rows = (fw.get("brackets_step2") or {}).get(fs)
        if not rows:
            die(f"{tables['_file']} has no Step 2 (multiple jobs) schedule for {fs!r}; add it before paying this employee")
        line_1g = ZERO
    else:
        if fs not in fw["brackets"]:
            die(f"{tables['_file']} has no federal schedule for filing status {fs!r}")
        rows, line_1g = fw["brackets"][fs], D(fw["standard_deduction"][fs]["normal"])
    adjusted = max(ZERO, annual - D(w4.get("step4b_deductions", 0)) - line_1g)           # line 1i
    per_period = bracket_tax(adjusted, rows, federal=True) / periods                     # line 2h
    per_period = max(ZERO, per_period - D(w4.get("step3_credits", 0)) / periods)         # line 3c
    return money(per_period + D(w4.get("step4c_extra_withholding", 0)))                  # line 4b


def california_income_tax(gross: Decimal, periods: int, de4: dict | None, tables: dict) -> Decimal:
    """EDD DE 44 Method B on annualized wages; the tax is prorated back to the pay period (Examples E and F)."""
    mb = tables["california"].get("method_b")
    if not mb:
        die(f"{tables['_file']} has no California Method B tables")
    de4 = de4 or {}
    status, allowances = de4.get("filing_status", "single"), int(de4.get("allowances", 0))
    if status == "married":
        col, table = ("married_2plus" if allowances >= 2 else "married_0_1"), "married"
    elif status == "head_of_household":
        col, table = "head_of_household", "head_of_household"
    else:
        col, table = "single", "single"
    annual = gross * periods
    if annual <= mb["low_income_exemption_annual"][col]:                                              # step 1
        return ZERO
    annual -= int(de4.get("additional_allowances", 0)) * D(mb["estimated_deduction_annual_per_allowance"])  # step 2
    taxable = max(ZERO, annual - D(mb["standard_deduction_annual"][col]))                             # step 3
    tax = bracket_tax(taxable, mb["rate_tables_annual"][table], federal=False)                        # step 4
    tax -= allowances * D(mb["exemption_allowance_annual_per_allowance"])                             # step 5
    return money(max(ZERO, tax) / periods + D(de4.get("extra_withholding", 0)))


def capped(gross: Decimal, ytd: Decimal, base) -> Decimal:
    """The part of this paycheck that still falls under an annual wage base."""
    if base is None:
        return gross
    return max(ZERO, min(gross, D(base) - ytd))


def compute_check(e: dict, employer: dict, tables: dict, periods: int, gross: Decimal, ytd_gross: Decimal,
                  adjustments: list[dict] | None = None) -> dict:
    """Every line of one paycheck. Pure: no file access."""
    fica, state = tables["fica"], e["state"]
    fit = federal_income_tax(gross, periods, e["w4"], tables)
    ss_wages = capped(gross, ytd_gross, fica["social_security"]["wage_base"])
    ss_ee = money(ss_wages * fica["social_security"]["employee_rate"])
    ss_er = money(ss_wages * fica["social_security"]["employer_rate"])
    med_ee = money(gross * fica["medicare"]["employee_rate"])
    med_er = money(gross * fica["medicare"]["employer_rate"])
    add = fica["medicare"]["additional_medicare"]
    add_med = money(max(ZERO, ytd_gross + gross - max(ytd_gross, D(add["threshold"]))) * add["rate"])
    futa_wages = capped(gross, ytd_gross, tables["futa"]["wage_base"])
    futa = money(futa_wages * tables["futa"]["effective_rate"])

    st = (employer.get("states") or {}).get(state)
    if st is None:
        die(f"{employer['name']} has no state block for {state} in employers.json (employee {e['id']})")
    pit = sdi = sui = ett = sui_wages = ZERO
    if state == "CA":
        ca = tables["california"]
        pit = california_income_tax(gross, periods, e.get("state_withholding"), tables)
        if not e.get("sdi_excluded"):
            sdi = money(capped(gross, ytd_gross, ca["sdi"].get("wage_base")) * ca["sdi"]["employee_rate"])
        sui_wages = capped(gross, ytd_gross, ca["sui"]["wage_base"])
        sui = money(sui_wages * st["sui_rate"])
        ett = money(capped(gross, ytd_gross, ca["ett"]["wage_base"]) * st["ett_rate"])
    elif state == "TX":
        sui_wages = capped(gross, ytd_gross, tables["texas_unemployment"]["wage_base"])
        sui = money(sui_wages * st["sui_rate"])
    else:
        die(f"state {state} is not supported (employee {e['id']}). Supported: TX, CA")

    adjustments = adjustments or []
    withheld = fit + ss_ee + med_ee + add_med + pit + sdi
    net = money(gross) - withheld + sum((D(a["amount"]) for a in adjustments), ZERO)
    s = lambda v: str(money(v))
    return {
        "employee_id": e["id"], "name": e["name"], "state": state,
        "gross": s(gross), "federal_income_tax": s(fit), "social_security_employee": s(ss_ee),
        "medicare_employee": s(med_ee), "additional_medicare": s(add_med), "state_income_tax": s(pit),
        "state_disability": s(sdi), "adjustments": adjustments, "net_pay": s(net),
        "social_security_employer": s(ss_er), "medicare_employer": s(med_er), "futa": s(futa),
        "state_unemployment": s(sui), "state_training_tax": s(ett),
        "wages": {"social_security": s(ss_wages), "futa": s(futa_wages), "state_unemployment": s(sui_wages)},
    }


# ---------------------------------------------------------------- runs

def totals(checks) -> dict:
    t = {k: ZERO for k in MONEY_KEYS + list(WAGE_KEYS.values())}
    for c in checks:
        for k in MONEY_KEYS:
            t[k] += D(c[k])
        for src, dst in WAGE_KEYS.items():
            t[dst] += D(c["wages"][src])
    return t


def federal_deposit(t: dict) -> Decimal:
    """The Form 941 deposit: income tax withheld plus both halves of Social Security and Medicare."""
    return (t["federal_income_tax"] + t["social_security_employee"] + t["social_security_employer"]
            + t["medicare_employee"] + t["medicare_employer"] + t["additional_medicare"])


def employer_taxes(t: dict) -> Decimal:
    return t["social_security_employer"] + t["medicare_employer"] + t["futa"] + t["state_unemployment"] + t["state_training_tax"]


def runs_dir(employer: dict) -> Path:
    return book() / "runs" / employer["key"]


def load_runs(employer: dict, year: int) -> list[dict]:
    return [json.loads(f.read_text()) for f in sorted(runs_dir(employer).glob(f"{year}-*.json"))]


def find_period(employer: dict, pay_date: date) -> dict:
    sched = pay_schedule(employer, pay_date.year)
    for p in sched:
        if p["pay_date"] == pay_date:
            return p
    near = [p["pay_date"].isoformat() for p in sched if abs((p["pay_date"] - pay_date).days) < 20]
    die(f"{pay_date} is not a scheduled pay date for {employer['name']}. Nearby: {', '.join(near)}. "
        f"For an off-cycle run pass --period A..B")


def liabilities_for(pay_date: date, checks: list[dict]) -> list[dict]:
    """What one run owes each agency and when. Rows with the same `group` are paid together."""
    all_ = totals(checks)
    ca = totals([c for c in checks if c["state"] == "CA"])
    tx = totals([c for c in checks if c["state"] == "TX"])
    q, month = quarter_of(pay_date), pay_date.strftime("%Y-%m")
    row = lambda agency, what, amount, due, group, how: {"agency": agency, "what": what, "amount": str(money(amount)),
                                                         "due": due.isoformat(), "group": group, "how": how}
    rows = [row("IRS", "Form 941 federal tax deposit", federal_deposit(all_), next_month_15th(pay_date), "fed:" + month,
                "IRS Direct Pay or EFTPS: Form 941, Federal Tax Deposit, " + q.replace("-", " "))]
    ca_wh = ca["state_income_tax"] + ca["state_disability"]
    if ca_wh:
        # EDD: an employer on the federal monthly schedule deposits monthly once withheld income tax reaches $350;
        # below that the deposit rides with the quarter.
        # Confirm against EDD's deposit requirements page each January.
        monthly = ca["state_income_tax"] >= 350
        rows.append(row("CA EDD", "DE 88 deposit: income tax withheld and disability insurance", ca_wh,
                        next_month_15th(pay_date) if monthly else quarter_due(q),
                        "ca-wh:" + (month if monthly else q),
                        "EDD e-Services: Pay and Report Payroll Taxes (DE 88), pay date " + pay_date.isoformat()))
    if ca["state_unemployment"] + ca["state_training_tax"]:
        rows.append(row("CA EDD", "Unemployment and training tax, paid with DE 9",
                        ca["state_unemployment"] + ca["state_training_tax"], quarter_due(q), "ca-ui:" + q,
                        "EDD e-Services: DE 9 and DE 9C for " + q))
    if tx["state_unemployment"]:
        rows.append(row("Texas TWC", "Unemployment tax, paid with the quarterly report", tx["state_unemployment"],
                        quarter_due(q), "tx-ui:" + q, "TWC Unemployment Tax Services, " + q))
    if all_["futa"]:
        rows.append(row("IRS", "Federal unemployment tax (Form 940)", all_["futa"], annual_due(pay_date.year),
                        f"futa:{pay_date.year}", "With Form 940. Deposit earlier in any quarter where the running total passes $500"))
    return rows


def make_run(employer: dict, tables: dict, period: dict, prior: list[dict], gross_overrides=(), adjusts=()) -> dict:
    """One pay run. `prior` holds the year's earlier runs (committed, or simulated when planning a year);
    they set each employee's year-to-date wages for the wage-base caps."""
    pay_date, periods = period["pay_date"], int(employer["pay_schedule"]["periods_per_year"])
    staff = active_employees(employer["key"], period["end"])
    if not staff:
        die(f"no active employees for {employer['key']} on {period['end']}")
    checks = []
    for e in staff:
        gross = money(monthly_pay(e, period["end"]) * 12 / periods)
        for g in gross_overrides:                       # --gross id=amount
            who, _, amt = g.partition("=")
            if who and who in e["id"]:
                gross = money(amt)
        if gross <= 0:
            die(f"{e['id']} has no pay set for {period['end']:%Y-%m}; pass --gross {e['id']}=AMOUNT")
        adj = []
        for a in adjusts:                               # --adjust id:label=amount
            who, _, rest = a.partition(":")
            label, sep, amt = rest.rpartition("=")
            if not sep:
                die(f"--adjust wants ID:LABEL=AMOUNT, got {a!r}")
            if who in e["id"]:
                adj.append({"label": label, "amount": str(money(amt))})
        before = [c for r in prior if date.fromisoformat(r["pay_date"]) < pay_date for c in r["checks"] if c["employee_id"] == e["id"]]
        c = compute_check(e, employer, tables, periods, gross, totals(before)["gross"], adj)
        c["ytd"] = {k: str(v) for k, v in totals(before + [c]).items()}
        checks.append(c)
    return {
        "employer": employer["key"], "employer_name": employer["name"], "ein": employer["ein"],
        "period_start": period["start"].isoformat(), "period_end": period["end"].isoformat(),
        "pay_date": pay_date.isoformat(), "periods_per_year": periods, "tables": tables["_file"],
        "estimate": tables["_estimate"], "created": datetime.now().isoformat(timespec="seconds"),
        "checks": checks, "liabilities": liabilities_for(pay_date, checks),
    }


def build_run(args, commit: bool) -> tuple[dict, dict]:
    employer = load_employer(args.employer)
    pay_date = date.fromisoformat(args.pay_date)
    if args.period:
        a, _, b = args.period.partition("..")
        period = {"start": date.fromisoformat(a), "end": date.fromisoformat(b), "pay_date": pay_date}
    else:
        period = find_period(employer, pay_date)
    tables = load_tables(pay_date.year, args.assume_tables)
    if commit and tables["_estimate"]:
        die("refusing to commit a run computed with another year's tax tables")
    return employer, make_run(employer, tables, period, load_runs(employer, pay_date.year), args.gross or (), args.adjust or ())


def print_run(run: dict):
    est = "   *** ESTIMATE: computed with another year's tax tables ***" if run["estimate"] else ""
    print(f"{run['employer_name']}  pay date {run['pay_date']}  period {run['period_start']} to {run['period_end']}"
          f"  ({run['tables']}){est}\n")
    print("%-22s%12s%12s%12s%12s%12s%12s%12s" % ("Employee", "Gross", "Fed tax", "Soc Sec", "Medicare", "State tax", "CA SDI", "NET PAY"))

    def row(name, t):
        print("%-22.22s%12s%12s%12s%12s%12s%12s%12s" % (
            name, t["gross"], t["federal_income_tax"], t["social_security_employee"],
            t["medicare_employee"] + t["additional_medicare"], t["state_income_tax"], t["state_disability"], t["net_pay"]))
    for c in run["checks"]:
        row(c["name"], totals([c]))
        for a in c["adjustments"]:
            print("%-22s  adjustment: %s %s" % ("", a["label"], fmt(a["amount"])))
    t = totals(run["checks"])
    row("TOTAL", t)
    print(f"\nEmployer taxes on top of gross: {fmt(employer_taxes(t))}   Total cost of this run: {fmt(t['gross'] + employer_taxes(t))}")
    print(f"Cash out on pay day (net pay): {fmt(t['net_pay'])}\n\nOwed to agencies from this run")
    for l in run["liabilities"]:
        print("  %-10s %11s  due %s  %s" % (l["agency"], fmt(l["amount"]), l["due"], l["what"]))


def group_liabilities(runs: list[dict]) -> dict[str, dict]:
    """Sum liabilities across runs by group, for example all January federal deposits."""
    groups: dict[str, dict] = {}
    for r in runs:
        for l in r["liabilities"]:
            g = groups.setdefault(l["group"], dict(l, total=ZERO))
            g["total"] += D(l["amount"])
            g["due"] = max(g["due"], l["due"])
    return groups


# ---------------------------------------------------------------- pay stubs

def stub_lines(run: dict, employer: dict, c: dict, e: dict) -> list[str]:
    """A pay stub as fixed-width text; the same lines become the .txt and the .pdf.
    Contents follow California Labor Code 226(a) for a salaried employee: gross wages, each deduction, net wages,
    the pay period dates, the employee's name and last four SSN digits, the employer's legal name and address.
    Only salaried exempt employees are supported, marked "flsa_exempt": true in employees.json, so no stub shows
    hours. A non-exempt California employee would need hours worked on the stub; that is not built."""
    y, rule = c["ytd"], "-" * 78
    basis = "salary, exempt" if e.get("flsa_exempt") else "salary"
    line = lambda label, cur, ytd: "  %-44s %14s %14s" % (label, fmt(cur), fmt(ytd))
    one = lambda label, cur: "  %-44s %14s" % (label, cur)
    out = [
        "PAY STUB", "",
        "Employer:    " + employer["name"], "             " + employer["address"], "             EIN " + employer["ein"],
        "Employee:    " + c["name"], "             " + (e.get("address") or "address on file"),
        "             SSN (last four): " + ssn_last4(e),
        f"Pay period:  {run['period_start']} to {run['period_end']}", "Pay date:    " + run["pay_date"],
        f"Pay basis:   {basis}; {fmt(D(c['gross']) * run['periods_per_year'])} a year in {run['periods_per_year']} pay periods",
        "", "  %-44s %14s %14s" % ("EARNINGS", "This period", "Year to date"), rule, line("Salary", c["gross"], y["gross"]),
        "", "  %-44s %14s %14s" % ("DEDUCTIONS", "This period", "Year to date"), rule,
    ]
    deductions = [("Federal income tax", "federal_income_tax"), ("Social Security", "social_security_employee"),
                  ("Medicare", "medicare_employee"), ("Additional Medicare", "additional_medicare"),
                  ("California income tax", "state_income_tax"), ("California disability insurance (SDI)", "state_disability")]
    for i, (label, k) in enumerate(deductions):
        if i < 3 or D(c[k]) or D(y[k]):
            out.append(line(label, c[k], y[k]))
    for a in c["adjustments"]:
        out.append(one("Adjustment: " + a["label"], fmt(a["amount"])))
    out += [rule, line("NET PAY", c["net_pay"], y["net_pay"]), "",
            one("PAID BY THE EMPLOYER (not deducted)", "This period"), rule,
            one("Social Security", fmt(c["social_security_employer"])), one("Medicare", fmt(c["medicare_employer"])),
            one("Federal unemployment tax", fmt(c["futa"])), one("State unemployment tax", fmt(c["state_unemployment"]))]
    if D(c["state_training_tax"]):
        out.append(one("California training tax", fmt(c["state_training_tax"])))
    if employer.get("sick_leave_note"):
        out += ["", employer["sick_leave_note"]]
    return out


def write_pdf(path: Path, lines: list[str]):
    """One US Letter page of Courier text, assembled by hand so no PDF library is needed."""
    esc = lambda s: "".join(ch if 32 <= ord(ch) <= 126 else "-" for ch in s).replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    content = "BT\n/F2 14 Tf\n54 738 Td\n13 TL\n"
    for i, l in enumerate(lines):
        if i == 1:
            content += "/F1 9.5 Tf\n"
        content += f"({esc(l)}) Tj T*\n"
    content += "ET\n"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 6 0 R /Resources << /Font << /F1 4 0 R /F2 5 0 R >> >> >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Courier-Bold >>",
        f"<< /Length {len(content)} >>\nstream\n{content}endstream",
    ]
    pdf, offsets = "%PDF-1.4\n", []
    for i, o in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += f"{i} 0 obj\n{o}\nendobj\n"
    xref = len(pdf)
    pdf += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n" + "".join(f"{off:010d} 00000 n \n" for off in offsets)
    pdf += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    path.write_bytes(pdf.encode("ascii"))


def write_stubs(employer: dict, run: dict) -> Path:
    folder = book() / "paystubs"
    folder.mkdir(parents=True, exist_ok=True)
    people = {e["id"]: e for e in load_employees()}
    for c in run["checks"]:
        lines = stub_lines(run, employer, c, people[c["employee_id"]])
        base = folder / f"{run['pay_date']}_{c['employee_id']}"
        base.with_suffix(".txt").write_text("\n".join(lines) + "\n")
        write_pdf(base.with_suffix(".pdf"), lines)
    return folder


# ---------------------------------------------------------------- open items

def upsert_open_item(key: str, line: str):
    """Add or replace one dated line in the to-do file (<book>/open_items.md, or ROGUE_OPEN_ITEMS). Lines this
    program owns end with a `payroll:<key>` tag; a line already ticked is left alone."""
    path = Path(os.environ.get("ROGUE_OPEN_ITEMS") or book() / "open_items.md").expanduser()
    if not path.exists():
        path.write_text("# Open items\n\n## Due\n\n")
    text = path.read_text().split("\n")
    tag = f"`payroll:{key}`"
    line = f"{line} {tag}"
    for i, old in enumerate(text):
        if tag in old:
            if not old.startswith("- [x]"):
                text[i] = line
            break
    else:
        if "## Due" not in [t.strip() for t in text]:
            die("open_items.md has no '## Due' section")
        text.insert([t.strip() for t in text].index("## Due") + 2, line)
    path.write_text("\n".join(text))


def post_open_items(employer: dict, run: dict):
    """The to-do lines a committed run creates: net pay on pay day, and one line per agency deposit with its due
    date. Deposit lines carry the running total for their month or quarter."""
    label = employer.get("label", employer["key"])
    pays = "; ".join(f"{c['name'].split()[0]} {fmt(c['net_pay'])}" for c in run["checks"])
    upsert_open_item(f"{employer['key']}:net:{run['pay_date']}",
                     f"- [ ] {run['pay_date']} | {label} | Pay net wages from {employer['paid_from']}: {pays} | "
                     f"runs/{employer['key']}/{run['pay_date']}.json")
    groups = group_liabilities(load_runs(employer, date.fromisoformat(run["pay_date"]).year))
    for key in sorted({l["group"] for l in run["liabilities"]}):
        g = groups[key]
        upsert_open_item(f"{employer['key']}:{key}",
                         f"- [ ] {g['due']} | {label} | Pay {g['agency']} {fmt(g['total'])}: {g['what']} "
                         f"(total so far for {key.split(':', 1)[1]}) | {g['how']}")


# ---------------------------------------------------------------- commands

def cmd_preview(args):
    _, run = build_run(args, commit=False)
    print_run(run)
    print("\nNothing was written. Use `run ... --commit` to record it.")


def cmd_run(args):
    employer, run = build_run(args, commit=args.commit)
    print_run(run)
    if not args.commit:
        print("\nDry run. Add --commit to write the run file, pay stubs and to-do lines.")
        return
    out = runs_dir(employer) / f"{run['pay_date']}.json"
    if out.exists():
        die(f"{out.relative_to(book())} already exists. A committed run is never overwritten; delete the file by hand "
            f"if it was a mistake, or use --period with another pay date for an off-cycle run.")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(run, indent=2) + "\n")
    stubs = write_stubs(employer, run)
    post_open_items(employer, run)
    print(f"\nRecorded:  {out.relative_to(book())}\nPay stubs: {stubs.relative_to(book())}/{run['pay_date']}_*.txt and .pdf")
    print("To-do lines added to open_items.md in the book (net pay on pay day, each agency deposit with its due date).")
    print("Next: `pay` for the payment sheet; after each payment, keep the confirmation with your records.")


def cmd_pay(args):
    employer = load_employer(args.employer)
    f = runs_dir(employer) / f"{args.pay_date}.json"
    if not f.exists():
        die(f"no committed run for {employer['key']} on {args.pay_date}")
    run = json.loads(f.read_text())
    print(f"Payment sheet: {employer['name']}, pay date {run['pay_date']}, from {employer['paid_from']}\n")
    for c in run["checks"]:
        print("  %-24s %12s   memo: Payroll %s to %s" % (c["name"], fmt(c["net_pay"]), run["period_start"], run["period_end"]))
    print("  %-24s %12s" % ("TOTAL", fmt(totals(run["checks"])["net_pay"])))
    # This tool does not move money. Net pay is meant to go out as recurring bank payments to saved recipients,
    # set up once from `plan`; this sheet is for checking them, or for sending by hand.
    # Employee bank details are never stored in the book; they stay in the bank's recipient list.
    print("\nSend these from the bank, or confirm the recurring payments match (see `plan`).")
    print("Keep each payment's confirmation with your records.")


def cmd_schedule(args):
    employer = load_employer(args.employer)
    print(f"{employer['name']}: {args.year} pay schedule ({employer['pay_schedule']['frequency']})\n")
    print("%-16s %-26s %s" % ("Pay date", "Period", "Federal deposit due"))
    for p in pay_schedule(employer, args.year):
        print("%-16s %-26s %s" % (f"{p['pay_date']:%a %Y-%m-%d}", f"{p['start']} to {p['end']:%m-%d}",
                                  f"{next_month_15th(p['pay_date']):%a %Y-%m-%d}"))
    print("\nQuarterly returns (Form 941, state reports): "
          + "".join(f"Q{n} due {quarter_due(f'{args.year}-Q{n}')}  " for n in range(1, 5)))
    print(f"Annual (W-2, W-3, Form 940): due {annual_due(args.year)}")


def print_groups(groups: dict, width: int):
    for key, g in sorted(groups.items(), key=lambda kv: (kv[1]["due"], kv[0])):
        print("  due %s  %-10s %12s  %-*.*s [%s]" % (g["due"], g["agency"], fmt(g["total"]), width, width, g["what"], key))


def cmd_plan(args):
    """Simulate every scheduled pay run of the year from zero, so the bank's recurring payments and the agencies'
    scheduled deposits can be set up in one sitting. Nothing is written."""
    employer = load_employer(args.employer)
    tables = load_tables(args.year, args.assume_tables)
    runs: list[dict] = []
    for p in pay_schedule(employer, args.year):
        runs.append(make_run(employer, tables, p, runs))
    est = "   *** ESTIMATE: another year's tax tables ***" if tables["_estimate"] else ""
    print(f"{employer['name']}: {args.year} plan from {tables['_file']}{est}\n")
    print(f"Net pay by pay date (set these up as recurring payments from {employer['paid_from']})")
    people = list(dict.fromkeys(c["name"] for r in runs for c in r["checks"]))
    print("  %-12s" % "Pay date" + "".join("%16.15s" % n.split()[0] for n in people) + "%14s" % "Total")
    last: dict[str, str] = {}
    for i, r in enumerate(runs):
        nets = {c["name"]: c["net_pay"] for c in r["checks"]}
        changed = i == 0 or any(n in nets and nets[n] != last.get(n) for n in people)
        last.update({n: nets.get(n, "0.00") for n in people})
        row = "  %-12s" % r["pay_date"] + "".join("%16s" % nets.get(n, "0.00") for n in people) + "%14s" % totals(r["checks"])["net_pay"]
        if changed:
            print(row + ("   <- amount changes (a wage cap or threshold was reached)" if i else ""))
        elif i == len(runs) - 1:
            print("  ...          same amounts on every pay date in between")
            print(row)
    print("\nDeposits to schedule (totals per agency and period)")
    print_groups(group_liabilities(runs), 52)
    t = totals([c for r in runs for c in r["checks"]])
    print(f"\nYear totals: gross {fmt(t['gross'])}, net pay {fmt(t['net_pay'])}, employer taxes {fmt(employer_taxes(t))}, "
          f"total cost {fmt(t['gross'] + employer_taxes(t))}")
    print("Assumes today's pay, W-4s and rates hold all year and every scheduled run happens. Re-run after any change.")
    print("How far ahead each can be scheduled (checked 2026-12-29): IRS Direct Pay and EFTPS 365 days; California EDD 90 days;")
    print("Texas TWC only within the month it is due. Bank recurring payments: set the send date so pay arrives by pay day.")


def cmd_liabilities(args):
    employer = load_employer(args.employer)
    runs = load_runs(employer, args.year)
    if not runs:
        die(f"no committed runs for {employer['key']} in {args.year}")
    print(f"{employer['name']}: payroll taxes owed from {len(runs)} committed runs in {args.year}\n")
    print_groups(group_liabilities(runs), 60)
    print("\nThis lists what the runs created, not what has been paid.")
    # Not built: matching these groups against recorded payments to print the unpaid balance for each.


def cmd_report(args):
    """Figures the quarterly and annual returns ask for, from committed runs only."""
    employer = load_employer(args.employer)
    if args.quarter:
        m = re.fullmatch(r"(\d{4})-Q([1-4])", args.quarter)
        if not m:
            die(f"bad quarter {args.quarter!r} (want 2027-Q1)")
        year, n = int(m.group(1)), int(m.group(2))
        runs = [r for r in load_runs(employer, year) if (date.fromisoformat(r["pay_date"]).month - 1) // 3 + 1 == n]
        title = args.quarter
    else:
        runs, title = load_runs(employer, args.year), str(args.year)
    if not runs:
        die(f"no committed runs for {employer['key']} in {title}")
    checks = [dict(c, pay_date=r["pay_date"]) for r in runs for c in r["checks"]]
    all_ = totals(checks)
    print(f"{employer['name']} (EIN {employer['ein']}): payroll report for {title}, {len(runs)} runs\n")
    print("Form 941" if args.quarter else "Federal totals for the year (Forms W-3 and 940)")
    print("  Line 2   Wages, tips and other compensation        %14s" % fmt(all_["gross"]))
    print("  Line 3   Federal income tax withheld               %14s" % fmt(all_["federal_income_tax"]))
    print("  Line 5a  Social Security wages %s x 12.4%%  %14s" % (fmt(all_["social_security_wages"]), fmt(all_["social_security_wages"] * D("0.124"))))
    print("  Line 5c  Medicare wages %s x 2.9%%         %14s" % (fmt(all_["gross"]), fmt(all_["gross"] * D("0.029"))))
    print("  Line 5d  Additional Medicare tax withheld          %14s" % fmt(all_["additional_medicare"]))
    print("  Total as withheld and matched                      %14s   (line 5 can differ by cents: 'fractions of cents', line 7)" % fmt(federal_deposit(all_)))
    months = sorted({c["pay_date"][:7] for c in checks})
    print("  Line 16  Tax liability by month: " + ", ".join(
        f"{m} {fmt(federal_deposit(totals([c for c in checks if c['pay_date'][:7] == m])))}" for m in months))
    print(f"\nFederal unemployment (Form 940): taxable wages {fmt(all_['futa_wages'])}, tax at 0.6% {fmt(all_['futa'])}")
    print("  Credit-reduction states add tax on Form 940 (California was 1.5% for 2026); check the Department of Labor list each November.")
    for code, name in (("CA", "California (DE 9 and DE 9C)"), ("TX", "Texas (TWC quarterly report)")):
        here = [c for c in checks if c["state"] == code]
        if not here:
            continue
        t = totals(here)
        print(f"\n{name}\n  Total wages {fmt(t['gross'])}; taxable unemployment wages {fmt(t['state_unemployment_wages'])}; "
              f"unemployment tax {fmt(t['state_unemployment'])}")
        if code == "CA":
            print(f"  Training tax {fmt(t['state_training_tax'])}; disability insurance withheld {fmt(t['state_disability'])}; "
                  f"income tax withheld {fmt(t['state_income_tax'])}")
        for who in sorted({c["name"] for c in here}):
            p = totals([c for c in here if c["name"] == who])
            print("    %-24s wages %12s   taxable %12s   state income tax withheld %10s" % (
                who, fmt(p["gross"]), fmt(p["state_unemployment_wages"]), fmt(p["state_income_tax"])))
    if not args.quarter:
        print("\nForm W-2 boxes per employee")
        for who in sorted({c["name"] for c in checks}):
            p = totals([c for c in checks if c["name"] == who])
            print(f"  {who}\n    1 wages {fmt(p['gross'])}   2 federal income tax {fmt(p['federal_income_tax'])}   "
                  f"3 Social Security wages {fmt(p['social_security_wages'])}   4 Social Security tax {fmt(p['social_security_employee'])}")
            print(f"    5 Medicare wages {fmt(p['gross'])}   6 Medicare tax {fmt(p['medicare_employee'] + p['additional_medicare'])}   "
                  f"16 state wages {fmt(p['gross'])}   17 state income tax {fmt(p['state_income_tax'])}   14 CA SDI {fmt(p['state_disability'])}")
    print("\nFigures come from committed runs only. Compare with the payments register before filing.")


def cmd_selftest(args):
    """Recompute the paychecks in <book>/selftest.json (or ROGUE_SELFTEST) and compare every listed line with the
    expected value. The cases should be real paychecks whose figures are known to be right (a prior provider's,
    for example). Each case: label, state, periods, gross, ytd_gross, w4, optional state_withholding, expect."""
    path = Path(os.environ.get("ROGUE_SELFTEST") or book() / "selftest.json").expanduser()
    if not path.exists():
        die(f"{path} not found. List known-good paychecks there.")
    fx = load_json(path)
    tables = load_tables(int(fx.get("tables_year", 2026)))
    fails = 0
    for case in fx["cases"]:
        e = {"id": case["label"], "name": case["label"], "state": case["state"], "w4": case["w4"],
             "state_withholding": case.get("state_withholding"), "sdi_excluded": case.get("sdi_excluded", False)}
        got = compute_check(e, {"name": "selftest", "states": fx["employer_states"]}, tables, int(case["periods"]),
                            D(case["gross"]), D(case.get("ytd_gross", "0")))
        bad = [(k, v, got[k]) for k, v in sorted(case["expect"].items()) if D(v) != D(got[k])]
        fails += bool(bad)
        print(("FAIL  " if bad else "ok    ") + case["label"])
        for k, want, have in bad:
            print(f"        {k}: expected {want}, computed {have}")
    print(f"\n{len(fx['cases']) - fails} of {len(fx['cases'])} cases match to the cent.")
    sys.exit(1 if fails else 0)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, func, help_, employer=True):
        sp = sub.add_parser(name, help=help_)
        if employer:
            sp.add_argument("--employer", required=True, help="an employer key or alias from employers.json")
        sp.set_defaults(func=func)
        return sp

    def run_args(sp):
        sp.add_argument("--pay-date", required=True, help="YYYY-MM-DD; a scheduled pay date unless --period is given")
        sp.add_argument("--period", help="A..B for an off-cycle run")
        sp.add_argument("--gross", action="append", metavar="ID=AMOUNT", help="override one employee's gross for this run")
        sp.add_argument("--adjust", action="append", metavar="ID:LABEL=AMOUNT", help="after-tax adjustment to net pay, such as a refund")
        sp.add_argument("--assume-tables", type=int, metavar="YEAR", help="preview only: use another year's tax tables")

    run_args(add("preview", cmd_preview, "compute a pay run and print it; writes nothing"))
    sp = add("run", cmd_run, "compute a pay run; with --commit, record it")
    run_args(sp)
    sp.add_argument("--commit", action="store_true")
    add("pay", cmd_pay, "payment sheet for a committed run").add_argument("--pay-date", required=True)
    add("schedule", cmd_schedule, "pay dates and deadlines for a year").add_argument("--year", type=int, default=date.today().year)
    sp = add("plan", cmd_plan, "the whole year's net pay and deposits, to schedule in one sitting")
    sp.add_argument("--year", type=int, default=date.today().year)
    sp.add_argument("--assume-tables", type=int, metavar="YEAR")
    add("liabilities", cmd_liabilities, "payroll taxes owed from committed runs").add_argument("--year", type=int, default=date.today().year)
    sp = add("report", cmd_report, "figures for the quarterly and annual returns")
    g = sp.add_mutually_exclusive_group(required=True)
    g.add_argument("--quarter", help="for example 2027-Q1")
    g.add_argument("--year", type=int)
    add("selftest", cmd_selftest, "recompute the book's known-good paychecks and compare to the cent", employer=False)
    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
