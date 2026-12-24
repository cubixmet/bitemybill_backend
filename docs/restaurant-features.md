# Restaurant features: how they work

Rules that are not obvious from the code. The API is under `/api/v1`. The tests are in `apps/orders/test_upgrades.py`.

| Feature | Where it is set or used | Rule |
| --- | --- | --- |
| Short codes | Menu item form; POS search | Unique in a restaurant, in any case. Enter in the POS search adds the dish. |
| Sizes and add-ons | Menu item form | One list of sizes for a dish. A size replaces the price, an add-on is added to it. When a size is required, the dish shows its lowest price. The server checks every choice and uses its own prices. |
| Suggestions | Menu item form; POS | Dishes that are in the order already, or were closed, are not offered again. |
| Categories | Menu item form | Can be added in the form. The same name in other capitals is the same category. |
| Combos | Combos page; POS | Only plain dishes (no size, add-on or note) are swapped for a combo. The bill keeps the parts and their prices as they were that day. |
| Combo report | Reports > Combos, `reports/combos/?from&to&by=day\|week\|month` | Paid, credit and completed bills. Cancelled bills are left out, refunds are taken off. |
| Printers | Printers | A rule for a dish wins over its main category, then its other categories, then its station. A printer without rules prints everything. A dish that no printer covers goes to the first kitchen printer. |
| Bill banner | Settings; `restaurants/current/bill-banner/` | Picture and text on bills only. Thermal printers get it in black and white. |
| Customer phone | POS, order, bill | A known number links the order to that customer. A new number makes a new customer. |
| Quantities | Everywhere | Order lines go to 3 decimals and stock to 4. Money is rounded to the paisa once for each line. |

## Routine tasks

A manager sets up a daily, weekly or monthly routine (`todos/routines/`). Each due day gets a task of its own, so history
stays when the routine is changed or removed. A monthly task on day 31 falls on the last day of a shorter month. A task is
overdue after its time and can still be done; it then counts as late. `todos/routines/progress/` gives the totals.

## Waste approval

Reporting waste (`inventory/items/{id}/waste/`, or what is left of a production batch) makes a pending entry and changes no
stock. Approving it (`inventory/waste-entries/{id}/approve/`) takes the stock out. Rejecting it needs a reason. Reporting
needs the inventory permission Create or Edit; deciding needs Approve. Nobody decides on their own entry, except the owner.

## Locked bills

A bill can be edited for 24 hours after it was completed, by the clock of the server. After that every route that changes it
is refused, whoever asks. To correct it, refund a part or reverse it (`orders/{id}/cancel/`), with a reason and the refund
permission. The old bill, the person and the reason stay on record.

## Updating a server

Migrations are not in git. After pulling, run `makemigrations` and then `migrate`, after a backup. All new columns have
defaults, so no existing data has to be changed.
