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

## Method

- Federal income tax: IRS Publication 15-T, Worksheet 1A (percentage method for automated payroll systems).
- California income tax: EDD DE 44 Method B on annualized wages, prorated to the pay period.
- Social Security, Medicare, Additional Medicare, federal and state unemployment, California disability: rate times wages, with each annual wage base tracked across the year's committed runs.
- Money is `Decimal`; each line is rounded half-up to cents once.

### Tax tables

`update-tables` types in no figure. Federal brackets, the standard deduction and the Social Security wage base come from [Tax-Calculator](https://taxcalc.pslmodels.org/) when its parameter file marks the year as known, otherwise from the IRS publications. California always comes from EDD. The build refuses to write unless the documents are for the requested year and the tables pass their own arithmetic, including EDD's worked examples.

Each employer's own unemployment rates are on its state rate notices and belong in `employers.json`.

## Test

`bin/rogue selftest` recomputes the paychecks listed in the book's `selftest.json` and compares every line. Use real paychecks whose figures you trust, such as a previous provider's. Run it after any change to the math or the tables.
