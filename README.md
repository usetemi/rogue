# rogue

Payroll for a very small company, run from the command line or by an agent instead of a web app. Built by [Temi](https://usetemi.com) to run its own payroll.

What is here today is the core: the pay math, pay runs, pay stubs and the figures for each tax return. It is plain Python with no dependencies. It does not move money and does not file anything.

## Scope

- Salaried, exempt employees.
- Texas and California.
- Semi-monthly or monthly pay.
- Not supported: other states, hourly pay and overtime, benefits and pre-tax deductions, garnishments, Forms W-4 from before 2020.

This computes by published methods and says which ones. It is not tax advice.

## How it is laid out

| Folder | What |
|---|---|
| `core/payroll.py` | Pay math, pay runs, pay stubs, liabilities, return figures |
| `core/update_tables.py` | Builds a year's tax tables from the published sources |
| `tables/` | One tax table file per year (public figures) |
| `templates/` | The shape of the data files you keep yourself |
| `schemas/` | Formats for payment and filing instructions and their receipts |
| `bin/rogue` | Launcher |

Your company's data is not in this repo. It lives in a private folder called the **book**:

```
book/
  employers.json          legal name, tax IDs, pay schedule, state accounts and unemployment rates
  people/<id>.json        one file per person: pay, Form W-4, state withholding form
  selftest.json           past paychecks known to be right, used as the test
  runs/<employer>/        written by the tool: one file per committed pay run (the ledger)
  paystubs/               written by the tool
  open_items.md           written by the tool: what to pay, to whom, by when
```

Copy `templates/` to start one. A `book/` folder inside this repo is git-ignored, as is `local/`.

## Use

Point the tool at the book, either in the environment or in `local/env`:

```
ROGUE_BOOK=/path/to/book
ROGUE_SECRETS=/path/to/file-of-NAME=value-lines     optional; holds identity numbers for pay stubs
```

```
bin/rogue schedule     --employer KEY --year 2027          pay dates and deadlines
bin/rogue plan         --employer KEY --year 2027          the year's net pay and deposits, to schedule in one sitting
bin/rogue preview      --employer KEY --pay-date 2027-01-15   compute a pay run; writes nothing
bin/rogue run          --employer KEY --pay-date 2027-01-15 --commit   record it: run file, stubs, to-do lines
bin/rogue pay          --employer KEY --pay-date 2027-01-15   payment sheet for a committed run
bin/rogue liabilities  --employer KEY --year 2027          taxes owed, by agency and due date
bin/rogue report       --employer KEY --quarter 2027-Q1    figures for the quarterly returns (--year for annual and W-2)
bin/rogue selftest                                         recompute known-good paychecks; must match to the cent
bin/rogue update-tables --year 2028                        build next year's tables (--write to save)
```

A committed run is never overwritten. Identity numbers are never stored in the book; a stub prints the last four digits from the secrets file. Employee bank details are never stored at all.

### It refuses rather than guesses

- **Off-cycle run:** `--period A..B` needs `--only ID` and `--gross ID=AMOUNT` for each person in it. Nobody is included by default.
- **Someone starts or leaves inside a period:** the run stops and asks for `--gross ID=AMOUNT` for the days worked. (`plan` prorates by calendar days, as a sketch.)
- **Ids are exact:** `--gross`, `--adjust` and `--only` must name a person in the run.
- **No W-4 or no state on file:** the run stops. People are left off payroll only by `status` or by their dates.
- **Unemployment rates are keyed by year.** A run for a year with no rate entered is an estimate and cannot be committed.
- **Run order:** a run dated before one already committed is refused, since it would leave the later run's year-to-date figures wrong.
- **Schedules it does not implement** (other pay days, other deposit schedules, California deposits for a semiweekly federal depositor) are errors, not approximations.

### Deposits and the to-do file

Federal deposits follow `federal_deposit_schedule` (monthly or semiweekly, with the $100,000 next-day rule). California withholding is due by the 15th of the next month once $350 of income tax has built up, otherwise with the quarter. Each deposit has one to-do line that carries what is still owed: tick it when paid, and a later run in the same month or quarter adds a new line for the difference.

A commit writes the pay stubs and to-do lines first and the run file last. If anything fails, no run was recorded and the same command can be run again.

### Switching from another provider mid-year

Put what the previous provider already paid each person in `opening_balances` in their file (see `templates/person.json`). It counts toward wage caps, stub year-to-date figures and the annual report.

## Method

- Federal income tax: IRS Publication 15-T, Worksheet 1A (percentage method for automated payroll systems).
- California income tax: EDD DE 44 Method B on annualized wages, prorated to the pay period.
- Social Security, Medicare, Additional Medicare, federal and state unemployment, California disability: rate times wages, with each annual wage base tracked across the year's committed runs.
- Money is `Decimal`; each line is rounded half-up to cents once.

### Tax tables

`update-tables` types in no figure. Federal schedules and the Social Security wage base come from IRS Publications 15-T and 15; California comes from EDD. The build refuses to write unless the documents are for the requested year and the tables pass their own arithmetic, including both of EDD's worked examples.

[Tax-Calculator](https://taxcalc.pslmodels.org/) is used as a cross-check: when it has final figures for the year, its brackets and standard deduction should imply the same schedules, and any difference is reported. It is never the source of a written file. In a year with a mid-year law change (2025 was one) its figures differ from the published withholding tables, and payroll follows the published tables. `--federal-source taxcalc` gives a look ahead before the IRS publishes.

Each employer's own unemployment rates are on its state rate notices and belong in `employers.json`.

## Test

`bin/rogue selftest` recomputes the paychecks listed in the book's `selftest.json` and compares every line. Use real paychecks whose figures you trust, such as a previous provider's. Run it after any change to the math or the tables.
