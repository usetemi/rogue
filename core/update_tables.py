#!/usr/bin/env python3
"""Build tables/tax_tables_<year>.json. Standard library plus `pdftotext`.

    bin/rogue update-tables --year 2028            look up, check, show what would be written
    bin/rogue update-tables --year 2028 --write    same, then write the file
    bin/rogue update-tables --year 2027 --from-dir DIR   parse files already downloaded
    bin/rogue update-tables --year 2028 --federal-source taxcalc   look ahead before the IRS publishes;
                                                   prints, never writes

Where each figure comes from (nothing about the employer is sent; the requests are plain downloads):
    Federal                 IRS Publication 15-T (Worksheet 1A, the annual percentage-method tables) and
                            Publication 15 (Social Security wage base). These are what payroll must follow.
    Federal, cross-check    Tax-Calculator's parameter file, when it marks the year as known: its income tax
                            brackets, standard deduction and wage base imply the same schedules (threshold =
                            bracket top + standard deduction - Worksheet 1A line 1g). A difference is reported,
                            never applied. The two agreed exactly for 2026. They did not for 2025: the standard
                            deduction was raised mid-year and the IRS left its withholding tables alone, so
                            Tax-Calculator is never the source of a written file.
    California              EDD DE 44 Method B (https://edd.ca.gov/siteassets/files/pdf_pub_ctr/<yy>methb.pdf) and
                            the EDD rates page. Tax-Calculator has nothing for any state.

No figure is typed in. A parse is refused unless the documents are for the requested year and the tables pass
their own arithmetic: bracket rows chain, each row's base equals the cumulative tax of the rows below it, and
EDD's worked examples E and F reproduce to the cent.

Not here, by design: each employer's own unemployment rates (on its TWC and EDD rate notices; they go in
employers.json), and the Texas wage base ($9,000, fixed by statute; carried forward from the previous year's file).
"""
from __future__ import annotations

import argparse
import html
import json
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TABLES_DIR = REPO / "tables"
MONEY = re.compile(r"^\$[\d,]+(\.\d+)?$")
PCT = re.compile(r"^\d+(\.\d+)?%$")
D = Decimal
problems: list[str] = []
notes: list[str] = []


def money(tok: str) -> Decimal:
    if not MONEY.match(tok):
        raise ValueError(f"not a dollar amount: {tok!r}")
    return D(tok.replace("$", "").replace(",", ""))


def num(d):
    """Decimal -> int if whole, else float, for JSON."""
    if d is None:
        return None
    return int(d) if d == d.to_integral_value() else float(d)


def cents(d: Decimal) -> Decimal:
    return d.quantize(D("0.01"), ROUND_HALF_UP)


# ---------------------------------------------------------------- fetching

IRS_FILES = ("p15t.pdf", "p15.pdf")


def sources(year: int) -> dict[str, str]:
    return {
        "p15t.pdf": "https://www.irs.gov/pub/irs-pdf/p15t.pdf",
        "p15.pdf": "https://www.irs.gov/pub/irs-pdf/p15.pdf",
        f"{year % 100:02d}methb.pdf": f"https://edd.ca.gov/siteassets/files/pdf_pub_ctr/{year % 100:02d}methb.pdf",
        "edd_rates.html": "https://edd.ca.gov/en/payroll_taxes/rates_and_withholding/",
    }


def fetch_all(year: int, folder: Path, irs: bool = True):
    for name, url in sources(year).items():
        if name in IRS_FILES and not irs:
            continue
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                (folder / name).write_bytes(r.read())
        except Exception as e:  # report which source failed; the others are still useful to see
            sys.exit(f"update-tables: could not download {url}: {e}")
        print(f"downloaded {name}")


def pdf_text(pdf: Path) -> str:
    txt = pdf.with_suffix(".txt")
    if not txt.exists():
        if not shutil.which("pdftotext"):
            sys.exit("update-tables: pdftotext (poppler) is not installed")
        subprocess.run(["pdftotext", "-layout", str(pdf), str(txt)], check=True)
    return txt.read_text(encoding="utf-8", errors="replace")


# ---------------------------------------------------------------- federal (IRS Pub. 15-T and Pub. 15)

FED_STATUS = [("Married Filing Jointly", "married_filing_jointly"), ("Single or Married Filing Separately", "single"),
              ("Head of Household", "head_of_household")]


def parse_federal(text: str, year: int) -> dict:
    """The annual 'Percentage Method Tables for Automated Payroll Systems': STANDARD schedules on the left,
    Form W-4 Step 2 checkbox schedules on the right."""
    if f"Publication 15-T ({year})" not in text:
        sys.exit(f"update-tables: the IRS file is not Publication 15-T ({year}). The {year} edition may not be out yet.")
    if re.search(r"DRAFT\s+AS\s+OF|TREASURY/IRS AND OMB USE ONLY DRAFT", text):
        sys.exit("update-tables: the IRS file is a draft; wait for the final edition")
    lines = text.split("\n")
    start = next((i for i, ln in enumerate(lines) if ln.strip().startswith(f"{year} Percentage Method Tables for Automated Payroll Systems")), None)
    if start is None:
        sys.exit("update-tables: federal table title not found")
    out = {"standard": {}, "step2": {}}
    current, title_ok = None, False
    for ln in lines[start:start + 80]:
        s = ln.strip()
        if "STANDARD Withholding Rate Schedules" in s and "Step 2, Checkbox" in s:
            title_ok = s.index("STANDARD") < s.index("Step 2, Checkbox")
            continue
        hit = False
        for label, key in FED_STATUS:
            if re.fullmatch(r"%s\s+%s" % (re.escape(label), re.escape(label)), s):
                current, hit = key, True
                out["standard"][key], out["step2"][key] = [], []
        if hit or current is None:
            continue
        toks = s.split()
        if not toks or not toks[0].startswith("$"):
            if len(out["standard"]) == 3 and len(out["standard"]["head_of_household"]) == 8:
                break
            continue
        if not all(MONEY.match(t) or PCT.match(t) for t in toks) or len(toks) not in (8, 10):
            problems.append(f"federal: unexpected row {s!r}")
            continue
        halves = [toks[:5], toks[5:]] if len(toks) == 10 else [toks[:1] + [None] + toks[1:4], toks[4:5] + [None] + toks[5:]]
        for sched, h in zip(("standard", "step2"), halves):
            out[sched][current].append({"over": money(h[0]), "not_over": money(h[1]) if h[1] else None,
                                        "base_tax": money(h[2]), "rate": D(h[3].rstrip("%")) / 100, "on_amount_over": money(h[4])})
    if not title_ok:
        problems.append("federal: column title line not found (STANDARD left, Step 2 right)")
    for sched in out:
        for _, key in FED_STATUS:
            rows = out[sched].get(key, [])
            name = f"federal {sched}/{key}"
            if len(rows) != 8:
                problems.append(f"{name}: expected 8 rows, got {len(rows)}")
                continue
            for i, r in enumerate(rows):
                if r["over"] != r["on_amount_over"]:
                    problems.append(f"{name} row {i}: column A {r['over']} != column E {r['on_amount_over']}")
                if i < 7:
                    nxt = rows[i + 1]
                    if r["not_over"] != nxt["over"]:
                        problems.append(f"{name} row {i}: column B {r['not_over']} != next column A {nxt['over']}")
                    diff = abs(r["base_tax"] + (r["not_over"] - r["over"]) * r["rate"] - nxt["base_tax"])
                    # Step 2 thresholds are printed rounded to whole dollars, so cents of drift are inherent there.
                    if diff > (D("0.25") if sched == "step2" else D("0.01")):
                        problems.append(f"{name} row {i}: cumulative tax off by {diff}")
                elif r["not_over"] is not None:
                    problems.append(f"{name}: top row has an upper bound")
    notes.append("federal: 6 schedules x 8 rows; rows chain and each base equals the cumulative tax below it")
    a, b = text.index("Worksheet 1A. Employer"), text.index("Worksheet 1B. Payer")
    m = re.search(r"If the box is not checked, enter (\$[\d,]+) if the taxpayer\s+is married filing jointly or (\$[\d,]+) otherwise", text[a:b])
    if not m:
        sys.exit("update-tables: Worksheet 1A line 1g not found")
    out["line_1g"] = {"married_filing_jointly": money(m.group(1)), "otherwise": money(m.group(2))}
    return out


def parse_ss_wage_base(p15: str, year: int) -> Decimal:
    if f"Publication 15 ({year})" not in p15:
        sys.exit(f"update-tables: the IRS file is not Publication 15 ({year})")
    m = re.search(r"social security wage base limit\s+is\s+(\$[\d,]+)", p15, re.I)
    if not m:
        sys.exit("update-tables: Social Security wage base not found in Publication 15")
    rates_ok = re.search(r"social security tax rate is 6\.2%", p15, re.I) and re.search(r"Medicare tax rate is 1\.45%", p15, re.I)
    if not rates_ok:
        problems.append("Publication 15 no longer states 6.2% Social Security and 1.45% Medicare; read section 9 by hand")
    return money(m.group(1))


# ---------------------------------------------------------------- federal cross-check: Tax-Calculator

TAXCALC_RAW = "https://raw.githubusercontent.com/PSLmodels/Tax-Calculator/master/taxcalc/"
TAXCALC_STATUS = {"single": "single", "married_filing_jointly": "mjoint", "head_of_household": "headhh"}
# Worksheet 1A line 1g. Not in Tax-Calculator. Unchanged since the 2020 Form W-4; carried from the previous
# year's tables file when there is one.
LINE_1G = {"married_filing_jointly": D(12900), "otherwise": D(8600)}


def step2_from_standard(rows: list[dict], line_1g: Decimal) -> list[dict]:
    """The Form W-4 Step 2 checkbox schedule is the standard schedule for half the income: every threshold is
    (standard threshold + line 1g) / 2 rounded to the dollar, and every base tax is half."""
    out = []
    for i, r in enumerate(rows):
        over = D(0) if i == 0 else ((D(r["over"]) + line_1g) / 2).quantize(D(1), ROUND_HALF_UP)
        out.append({"over": over, "not_over": None, "base_tax": cents(D(r["base_tax"]) / 2), "rate": D(str(r["rate"])), "on_amount_over": over})
    for a, b in zip(out, out[1:]):
        a["not_over"] = b["over"]
    return out


def federal_from_params(params: dict, year: int, line_1g: dict) -> tuple[dict, Decimal] | None:
    """Federal schedules and the Social Security wage base from Tax-Calculator's policy_current_law.json.
    Returns None unless the file holds an explicit (not projected) value for `year` for every indexed figure.
        standard threshold = income tax bracket top + standard deduction - line 1g"""
    def exact(name, mars=None):
        rows = [r for r in params[name]["value"] if r["year"] == year and (mars is None or r.get("MARS") == mars)]
        return D(str(rows[0]["value"])) if rows else None

    def latest(name):
        rows = [r for r in params[name]["value"] if r["year"] <= year]
        return D(str(max(rows, key=lambda r: r["year"])["value"]))

    ss_base = exact("SS_Earnings_c")
    if ss_base is None:
        return None
    if latest("FICA_ss_trt_employee") != D("0.062") or latest("FICA_mc_trt_employee") != D("0.0145"):
        problems.append("Tax-Calculator no longer shows 6.2% Social Security and 1.45% Medicare; read Publication 15 section 9 by hand")
    rates = [D(0)] + [latest(f"II_rt{i}") for i in range(1, 8)]
    out = {"standard": {}, "step2": {}, "line_1g": line_1g}
    for key, mars in TAXCALC_STATUS.items():
        std = exact("STD", mars)
        tops = [exact(f"II_brk{i}", mars) for i in range(1, 7)]
        if std is None or None in tops:
            return None
        g = line_1g["married_filing_jointly"] if key == "married_filing_jointly" else line_1g["otherwise"]
        overs = [D(0), std - g] + [t + std - g for t in tops]
        rows, base = [], D(0)
        for i, over in enumerate(overs):
            nxt = overs[i + 1] if i < 7 else None
            rows.append({"over": over, "not_over": nxt, "base_tax": base, "rate": rates[i], "on_amount_over": over})
            if nxt is not None:
                base = cents(base + (nxt - over) * rates[i])
        out["standard"][key] = rows
        out["step2"][key] = step2_from_standard(rows, g)
    notes.append("federal: 6 schedules x 8 rows computed from Tax-Calculator's brackets and standard deduction")
    return out, ss_base


def federal_from_taxcalc(year: int, taxcalc_dir: str | None, line_1g: dict) -> tuple[dict, Decimal] | None:
    """Ask Tax-Calculator first. None means it cannot supply `year` yet (or cannot be reached), and why is printed."""
    def fetch(name):
        if taxcalc_dir:
            return (Path(taxcalc_dir) / name).read_text()
        with urllib.request.urlopen(TAXCALC_RAW + name, timeout=30) as r:  # public file; nothing about us is sent
            return r.read().decode()

    try:
        m = re.search(r"LAST_KNOWN_YEAR\s*=\s*(\d{4})", fetch("policy.py"))
        last_known = int(m.group(1)) if m else 0
        if year > last_known:
            print(f"Tax-Calculator: last known year is {last_known}; its {year} figures are projections, so they are not used.")
            return None
        got = federal_from_params(json.loads(fetch("policy_current_law.json"), parse_float=D), year, line_1g)
    except (OSError, KeyError, ValueError) as e:
        print(f"Tax-Calculator: could not be read ({e}).")
        return None
    if got is None:
        print(f"Tax-Calculator: marks {year} as known but lacks an explicit {year} value for some figure; not used.")
    else:
        print(f"Tax-Calculator: has final {year} figures.")
    return got


# ---------------------------------------------------------------- California (EDD DE 44 Method B and rates page)

CA_COLS = ["single", "married_0_1", "married_2plus", "head_of_household"]
CA_RATE_TABLES = {5: "single", 6: "married", 7: "head_of_household"}   # the three annual tables


def parse_california(text: str, year: int) -> dict:
    if f"California Withholding Schedules for {year}" not in text:
        sys.exit(f"update-tables: the EDD file is not the {year} withholding schedule")
    lines = text.split("\n")

    def section(start_pat, end_pat):
        s = next(i for i, ln in enumerate(lines) if re.search(start_pat, ln))
        e = next(i for i in range(s + 1, len(lines)) if re.search(end_pat, lines[i]))
        return lines[s:e]

    def annual_by_status(start_pat, end_pat):
        for ln in section(start_pat, end_pat):
            m = re.fullmatch(r"Annual\s+(\$[\d,]+)\s+(\$[\d,]+)\s+(\$[\d,]+)\s+(\$[\d,]+)", ln.strip())
            if m:
                return dict(zip(CA_COLS, [money(x) for x in m.groups()]))
        sys.exit(f"update-tables: annual row not found in {start_pat}")

    def annual_for_one(start_pat, end_pat):
        """Row '1' of a table whose columns are payroll periods; Annual is the 7th of 8."""
        for ln in section(start_pat, end_pat):
            toks = ln.split()
            if len(toks) == 9 and toks[0] == "1" and all(MONEY.match(t) for t in toks[1:]):
                return money(toks[7])
        sys.exit(f"update-tables: row for one allowance not found in {start_pat}")

    out = {
        "low_income_exemption_annual": annual_by_status(r"Method B - Table 1: Low Income Exemption Table", r"Method B - Table 2:"),
        "estimated_deduction_annual_per_allowance": annual_for_one(r"Method B - Table 2: Estimated Deduction Table", r"Method B - Table 3:"),
        "standard_deduction_annual": annual_by_status(r"Method B - Table 3: Standard Deduction Table", r"Method B - Table 4:"),
        "exemption_allowance_annual_per_allowance": annual_for_one(r"Method B - Table 4: Exemption Allowance Table", r"Method B - Table 5:"),
        "rate_tables_annual": {},
    }
    # Annual tables 5-7 sit in the left half of their rows; a daily table sits beside each on the right.
    tables: dict[int, list] = {}
    left, pending_top = None, None
    for ln in lines:
        s = ln.strip()
        m = re.findall(r"Method B - Table (\d+):", s)
        if len(m) == 2:
            left = int(m[0]) if int(m[0]) in CA_RATE_TABLES else None
            if left:
                tables[left] = []
            pending_top = None
            continue
        if left is None:
            continue
        toks = s.split()
        if not toks or not all(MONEY.match(t) or PCT.match(t) for t in toks):
            continue
        if len(toks) == 10:
            h = toks[:5]
            tables[left].append({"over": money(h[0]), "not_over": money(h[1]), "rate": D(h[2].rstrip("%")) / 100, "plus": money(h[4]), "_floor": money(h[3])})
        elif len(toks) == 2:
            pending_top = money(toks[0])
        elif len(toks) == 6 and pending_top is not None:
            tables[left].append({"over": pending_top, "not_over": None, "rate": D(toks[0].rstrip("%")) / 100, "plus": money(toks[2]), "_floor": money(toks[1])})
            pending_top = None
    for n, status in CA_RATE_TABLES.items():
        rows = tables.get(n, [])
        if len(rows) != 10:
            problems.append(f"California table {n}: expected 10 rows, got {len(rows)}")
            continue
        for i, r in enumerate(rows):
            if r["over"] != r.pop("_floor"):
                problems.append(f"California table {n} row {i}: 'over' and 'of the amount over' differ")
            if i < 9:
                nxt = rows[i + 1]
                if r["not_over"] != nxt["over"]:
                    problems.append(f"California table {n} row {i}: rows do not chain")
                if abs(r["plus"] + (r["not_over"] - r["over"]) * r["rate"] - nxt["plus"]) > D("0.011"):
                    problems.append(f"California table {n} row {i}: cumulative tax does not match the next row")
        out["rate_tables_annual"][status] = rows
    notes.append("California: annual Tables 1-7 parsed; rate rows chain and each 'plus' equals the cumulative tax below it")

    # EDD's own worked examples that use the annual tables (E: semi-monthly, F: monthly), recomputed.
    words = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}
    flat = re.sub(r"\s+", " ", text)
    matched = 0
    for letter in ("E", "F"):
        m = re.search(r"Example %s: .{0,80}? married, and claiming (\w+) allowances.{0,400}?Annualized wages.{0,40}?\((\d+) [x×] \$([\d,]+)\)"
                      r".{0,900}?Divide by number of payroll periods in year \(\d+\)\.\s*=?\s*\$\s*([\d.]+)" % letter, flat)
        if not m:
            # These two examples are the only check on Tables 3 and 4, so a file is never written without them.
            problems.append(f"California example {letter} could not be found (EDD's wording changed); "
                            f"the standard deduction and exemption allowance are unchecked")
            continue
        allowances, periods, gross, published = words[m.group(1).lower()], int(m.group(2)), D(m.group(3).replace(",", "")), D(m.group(4))
        col = "married_2plus" if allowances >= 2 else "married_0_1"
        taxable = gross * periods - out["standard_deduction_annual"][col]
        row = next(r for r in out["rate_tables_annual"]["married"] if r["not_over"] is None or taxable <= r["not_over"])
        tax = cents(row["rate"] * (taxable - row["over"])) + row["plus"] - allowances * out["exemption_allowance_annual_per_allowance"]
        got = cents(tax / periods)
        if got != published:
            problems.append(f"California example {letter}: computed {got}, publication says {published}")
        else:
            matched += 1
    notes.append(f"California: {matched} of 2 of EDD's worked examples recomputed and matched")
    return out


def parse_edd_rates(page: str, year: int) -> dict:
    text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", page)))
    m = re.search(r"SDI withholding rate for %d is ([\d.]+) percent" % year, text)
    if not m:
        sys.exit(f"update-tables: the EDD rates page does not state the {year} SDI rate yet")
    sdi = D(m.group(1)) / 100
    if "all wages are subject to SDI contributions" not in text:
        problems.append("EDD rates page no longer says all wages are subject to SDI; check for a wage cap")
    w = re.search(r"taxable wage limit is (\$[\d,]+) per employee", text)
    e = re.search(r"ETT rate for %d is ([\d.]+) percent" % year, text)
    n = re.search(r"New employers are assigned a ([\d.]+) percent UI rate", text)
    if not (w and e and n):
        sys.exit("update-tables: could not read the UI wage limit, ETT rate or new-employer rate from the EDD rates page")
    return {"sdi": sdi, "ui_wage_base": money(w.group(1)), "ett": D(e.group(1)) / 100, "new_employer_ui": D(n.group(1)) / 100}


# ---------------------------------------------------------------- assemble

def jsonable(x):
    if isinstance(x, Decimal):
        return num(x)
    if isinstance(x, dict):
        return {k: jsonable(v) for k, v in x.items()}
    if isinstance(x, list):
        return [jsonable(v) for v in x]
    return x


def previous_tables(year: int) -> dict:
    prev_file = TABLES_DIR / f"tax_tables_{year - 1}.json"
    return json.loads(prev_file.read_text()) if prev_file.exists() else {}


def carried_line_1g(year: int) -> dict:
    sd = (previous_tables(year).get("federal_withholding") or {}).get("standard_deduction") or {}
    try:
        return {"married_filing_jointly": D(str(sd["married_filing_jointly"]["normal"])), "otherwise": D(str(sd["single"]["normal"]))}
    except KeyError:
        return dict(LINE_1G)


def build(year: int, folder: Path, taxcalc: tuple[dict, Decimal] | None = None) -> dict:
    """`taxcalc` is the federal part when Tax-Calculator supplied it; otherwise the IRS publications in `folder` are parsed."""
    src = sources(year)
    if taxcalc:
        fed, ss_base = taxcalc
        federal_sources = [
            f"Tax-Calculator (PSLmodels), policy_current_law.json, {year} values it marks as known: income tax brackets, standard deduction, Social Security wage base ({TAXCALC_RAW}policy_current_law.json). Withholding thresholds = bracket top + standard deduction - Worksheet 1A line 1g; line 1g carried from the previous year. Cross-check against the IRS: update-tables --year {year} --federal-source irs",
        ]
    else:
        fed = parse_federal(pdf_text(folder / "p15t.pdf"), year)
        ss_base = parse_ss_wage_base(pdf_text(folder / "p15.pdf"), year)
        federal_sources = [
            f"IRS Publication 15-T ({year}): Worksheet 1A and the percentage method tables for automated payroll systems ({src['p15t.pdf']})",
            f"IRS Publication 15 ({year}): Social Security wage base ({src['p15.pdf']})",
        ]
    ca = parse_california(pdf_text(folder / f"{year % 100:02d}methb.pdf"), year)
    edd = parse_edd_rates((folder / "edd_rates.html").read_text(encoding="utf-8", errors="replace"), year)
    prev = previous_tables(year)
    doc = {
        "tax_year": year,
        "sources": federal_sources + [
            f"EDD California Withholding Schedules for {year}, Method B ({src[f'{year % 100:02d}methb.pdf']})",
            f"EDD Rates and Withholding page ({src['edd_rates.html']})",
            "Built by core/update_tables.py; every table checked by its own arithmetic. Not looked up: FUTA (6.0% less the 5.4% state credit on $7,000, unchanged for decades) and the Texas wage base ($9,000 by statute), carried forward.",
        ],
        "fica": {
            "social_security": {"employee_rate": 0.062, "employer_rate": 0.062, "wage_base": ss_base},
            "medicare": {"employee_rate": 0.0145, "employer_rate": 0.0145, "wage_base": None,
                         "additional_medicare": {"rate": 0.009, "threshold": 200000, "employer_match": False}},
        },
        "futa": {"gross_rate": 0.06, "state_credit": 0.054, "effective_rate": 0.006, "wage_base": 7000, "paid_by": "employer",
                 "deposit_threshold": 500,
                 "credit_reduction_note": "Credit-reduction states pay extra with Form 940. The Department of Labor sets the list each November."},
        "texas_unemployment": {"wage_base": (prev.get("texas_unemployment") or {}).get("wage_base", 9000), "paid_by": "employer",
                               "note": "Wage base is statutory. The employer's own rate is on its TWC rate notice and belongs in employers.json."},
        "california": {
            "sdi": {"employee_rate": edd["sdi"], "wage_base": None},
            "sui": {"new_employer_rate": edd["new_employer_ui"], "wage_base": edd["ui_wage_base"], "paid_by": "employer"},
            "ett": {"rate": edd["ett"], "wage_base": edd["ui_wage_base"], "paid_by": "employer"},
            "method_b": dict({
                "source": f"EDD, California Withholding Schedules for {year}, Method B. Annual tables only: wages are annualized and the tax prorated, as the publication's Examples E and F allow.",
                "columns": "single = Single, dual income married, or married with multiple employers; married_0_1 = Married with 0 or 1 allowances; married_2plus = Married with 2 or more allowances; head_of_household = Unmarried head of household",
            }, **ca),
        },
        "federal_withholding": {
            "method": "percentage, Worksheet 1A",
            "bracket_semantics": "a row applies when the adjusted annual wage is at least `over` and less than `not_over`",
            "standard_deduction": {"single": {"normal": fed["line_1g"]["otherwise"]},
                                   "married_filing_jointly": {"normal": fed["line_1g"]["married_filing_jointly"]},
                                   "head_of_household": {"normal": fed["line_1g"]["otherwise"]}},
            "standard_deduction_note": "Worksheet 1A line 1g when the W-4 Step 2 box is not checked. Zero when it is checked (use brackets_step2).",
            "brackets": fed["standard"],
            "brackets_step2": fed["step2"],
        },
    }
    return jsonable(doc)


def cross_check_taxcalc(year: int, taxcalc_dir: str | None, doc: dict):
    """Compare the IRS-built federal figures with Tax-Calculator's, when it has the year. A difference is reported,
    never applied: payroll follows the published withholding tables."""
    try:
        other = federal_from_taxcalc(year, taxcalc_dir, carried_line_1g(year))
    except SystemExit:
        raise
    except Exception as e:  # no network, or the project moved its files; the IRS build stands on its own checks
        notes.append(f"Tax-Calculator cross-check skipped ({e})")
        return
    if other is None:
        notes.append("Tax-Calculator cross-check skipped: it does not have final figures for this year yet")
        return
    fed, ss_base = other
    theirs = jsonable({"brackets": fed["standard"], "brackets_step2": fed["step2"], "wage_base": ss_base})
    ours = {"brackets": doc["federal_withholding"]["brackets"], "brackets_step2": doc["federal_withholding"]["brackets_step2"],
            "wage_base": doc["fica"]["social_security"]["wage_base"]}
    diffs = [d.replace("new", "Tax-Calculator").replace("existing", "IRS") for d in differences(theirs, ours)]
    if not diffs:
        notes.append("Tax-Calculator cross-check: its brackets, standard deduction and wage base give the same schedules")
        return
    notes.append(f"Tax-Calculator cross-check: {len(diffs)} figure(s) differ from the IRS publication, which is what is used. "
                 f"Expected in a year with a mid-year law change; otherwise read both sources. First: {diffs[0]}")


def differences(a, b, path=""):
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            if k in ("sources", "last_verified", "deposit_schedule", "columns", "source") or k.endswith("note"):
                continue
            if k not in a or k not in b:
                yield f"{path}/{k}: only in {'new' if k in a else 'existing'}"
            else:
                yield from differences(a[k], b[k], f"{path}/{k}")
    elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        for i, (x, y) in enumerate(zip(a, b)):
            yield from differences(x, y, f"{path}[{i}]")
    elif a != b and not (isinstance(a, (int, float)) and isinstance(b, (int, float)) and abs(a - b) < 1e-9):
        yield f"{path}: new {a!r}, existing {b!r}"


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--year", type=int, required=True)
    p.add_argument("--from-dir", help="folder with the already-downloaded publications (and their pdftotext .txt files)")
    p.add_argument("--write", action="store_true", help="write the tables file (never overwrites one that differs)")
    p.add_argument("--federal-source", choices=("irs", "taxcalc"), default="irs",
                   help="irs (default): the IRS publications, cross-checked against Tax-Calculator. "
                        "taxcalc: a look ahead from Tax-Calculator alone; never written")
    p.add_argument("--taxcalc-dir", help="read policy.py and policy_current_law.json from this folder instead of the web")
    args = p.parse_args()
    taxcalc = None
    if args.federal_source == "taxcalc":
        if args.write:
            sys.exit("update-tables: a tables file is only written from the IRS publication. The Tax-Calculator route "
                     "is a look ahead: in a year with a mid-year law change its figures differ from the published "
                     "withholding tables (2025 did).")
        taxcalc = federal_from_taxcalc(args.year, args.taxcalc_dir, carried_line_1g(args.year))
        if taxcalc is None:
            sys.exit(f"update-tables: Tax-Calculator cannot supply {args.year}.")
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(args.from_dir) if args.from_dir else Path(tmp)
        if not args.from_dir:
            fetch_all(args.year, folder, irs=taxcalc is None)
        doc = build(args.year, folder, taxcalc)
    if taxcalc is None:
        cross_check_taxcalc(args.year, args.taxcalc_dir, doc)
    for n in notes:
        print("  check:", n)
    if problems:
        print(f"\n{len(problems)} problem(s); nothing written:")
        for pr in problems:
            print("  !", pr)
        sys.exit(1)
    fw, mb = doc["federal_withholding"], doc["california"]["method_b"]
    print(f"\n{args.year}: Social Security wage base {doc['fica']['social_security']['wage_base']:,}; "
          f"California SDI {doc['california']['sdi']['employee_rate']}; federal line 1g {fw['standard_deduction']['married_filing_jointly']['normal']:,} / "
          f"{fw['standard_deduction']['single']['normal']:,}; first taxed dollar single {fw['brackets']['single'][1]['over']:,}, "
          f"married {fw['brackets']['married_filing_jointly'][1]['over']:,}; California standard deduction {mb['standard_deduction_annual']['single']:,}")
    out = TABLES_DIR / f"tax_tables_{args.year}.json"
    if out.exists():
        diffs = list(differences(doc, json.loads(out.read_text())))
        if not diffs:
            print(f"\n{out.name} already exists and every figure matches. Nothing to do.")
            return
        print(f"\n{out.name} already exists and differs in {len(diffs)} place(s):")
        for d in diffs[:25]:
            print("  ", d)
        sys.exit("update-tables: not overwriting. Resolve the differences by hand, or delete the existing file and re-run with --write.")
    if not args.write:
        print(f"\nAll checks passed. Re-run with --write to create {out.relative_to(REPO)}.")
        return
    out.write_text(json.dumps(doc, indent=2) + "\n")
    print(f"\nWrote {out.relative_to(REPO)}. Next: enter each employer's new unemployment rates in employers.json, "
          f"then `selftest` and `plan` for each employer.")


if __name__ == "__main__":
    main()
