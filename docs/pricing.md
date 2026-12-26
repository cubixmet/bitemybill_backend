# Module prices and the wallet

Prices are in `CATALOG_MODULES` (`apps/restaurants/constants.py`), and again in the website's `src/data/modules.ts`: change
both. A server keeps its own prices until `python manage.py set_module_prices --apply`. Without `--apply` it only shows
the differences.

## The market, checked on the sellers' own pages on 25 December 2026

Prices are without GST.

| Product | Price | What it includes |
| --- | --- | --- |
| Petpooja Base | ₹12,000 | Billing, menu, inventory, 90+ reports, Zomato and Swiggy |
| Petpooja Operations, Growth | ₹20,000 | Base, captain app, kitchen display, QR ordering and more |
| Petpooja Marketing, Growth | ₹20,000 | Loyalty, customers, feedback, own website |
| Restrofi Premium | ₹699 a month | Everything for one outlet, with kitchen display, loyalty and expenses |
| Reelo Growth | ₹3,250 a month | Loyalty and campaigns only |
| Zoho Books Standard | ₹899 a month | Accounting only |
| Zoho Payroll | Free to 10 people, then ₹1,000 a month | Payroll only |

Petpooja's page does not say how long its price lasts. We read it as a year, as buyers' guides do.

## What we charge

| Set | A month | A year |
| --- | --- | --- |
| Starting set: orders, tables, kitchen, billing, menu, reports | ₹199 | ₹2,388 |
| Full service: starting set, inventory, staff, customers, expenses, customer app | ₹385 | ₹4,620 |
| Everything except the custom website | ₹658 | ₹7,896 |
| Everything | ₹957 | ₹11,484 |

- Decided on 25 December 2026: we are new, so price is how we get in. Everything except the custom website stays below
  Restrofi's ₹699, and everything together below Petpooja's Base.
- We have no Zomato or Swiggy connection. Petpooja includes one, so we must be cheaper.
- The custom website's price is for keeping it running. Designing it is work by hand: agree a separate price first.
- A price can go down at any time. Our terms promise restaurants 30 days' notice before it goes up.

## The wallet, the same rules as Cubosites

- A module is charged for each day it was on at any moment: monthly price ÷ 30, never more than a month's price.
- **No GST is charged**: Cubixmet is not registered (25 December 2026). After registering, set `BILLING_GST_PERCENT=18` in
  `.env`, change the website's wording, and tell restaurants 30 days before. It is then a line of its own.
- The smallest top-up is ₹199 (`MIN_TOP_UP`).
- `daily_charges` runs at 00:20. It notes the day, bills finished months once and pays them from the wallet.
- A bill is paid whole or stays due. New money pays the oldest bill first.
- Three unpaid bills mark the account for deletion. Nothing is deleted by itself.
- The welcome credit covers one full month.
- **Different from Cubosites:** an empty wallet does not stop new orders or bills. Our published terms do not say it does,
  and it would stop a restaurant in the middle of service.
