# WhatsApp automation: provider assessment and plan

Nothing here is built yet. Meta's rules were read in December 2026; they change often, so check the linked pages again
before each step.

## Decisions Meta's rules make for us

| Topic | Rule | Effect on BiteMyBills |
| --- | --- | --- |
| Our role | A [Tech Provider](https://developers.facebook.com/documentation/business-messaging/whatsapp/solution-providers/overview) serves other businesses but has no credit line | **Each restaurant adds its own card at Meta and pays Meta directly.** We can charge only for our software |
| Sign-up | [Embedded Signup](https://developers.facebook.com/documentation/business-messaging/whatsapp/embedded-signup/versions) v5 is current (20 October 2026). v2 and v3 have ended | Build for v5 |
| Number already on the WhatsApp Business app | v5 lets it [stay on the phone](https://developers.facebook.com/documentation/business-messaging/whatsapp/embedded-signup/onboarding-business-app-users) and work with us too | Restaurants can keep their number. Broadcast lists on the phone stop, and linked devices must be linked again |
| Ownership | The restaurant owns its accounts and number, and can remove us at any time | Expect disconnection at any moment |
| Starting a conversation | Only with a template that Meta approved. Free text only within 24 hours of the customer's last message | Every automation needs a template for each restaurant |
| Consent | [Opt-in is required](https://developers.facebook.com/documentation/business-messaging/whatsapp/getting-opt-in), naming the restaurant | We hold no such consent for existing customers. A phone number on an order is not enough |
| Volume | A new business may reach [250 different people in 24 hours](https://developers.facebook.com/documentation/business-messaging/whatsapp/messaging-limits), outside replies; 2,000 after its own verification | Shared by all numbers of that business. Show it in the app |
| New restaurants | [10 accounts in 7 days](https://developers.facebook.com/documentation/business-messaging/whatsapp/embedded-signup/overview); 200 after business verification, App Review and access verification | Enough to begin with |

**Accounts are being split.** A WhatsApp account now holds the number, and a Messaging account holds templates, billing and
webhooks. The old `waba_id` is the Messaging account's id. We store both ids.

**Cost.** Meta charges for each [delivered message](https://developers.facebook.com/documentation/business-messaging/whatsapp/pricing).
Since 1 October 2026 that includes order updates sent inside the 24-hour window, and replies after the first 1,000 a month
for each number. Other companies report about ₹0.86 for marketing and ₹0.12 for order updates in India, before tax. We
could not open Meta's own INR list, so confirm it there before quoting a price.

## What Cubixmet already has at Meta

As of 24 December 2026.

| Item | State |
| --- | --- |
| Business portfolio | CUBIXMET LLP, **verified** on 9 July 2026 |
| Facebook Page | Cubixmet, owned by the portfolio |
| Developer app | **Cubixmet**, owned by the portfolio, unpublished, with the WhatsApp use case. Hardly used, no webhook. Use this one |
| Tech Provider | Independent, business step approved. App Review is what is left |
| App Review | Draft, **not submitted** (the Tech Provider page wrongly says "In review"). Category and legal page addresses set. Missing: icon (Meta fails to save it), two recordings. It cannot be edited or cancelled once submitted |
| Facebook Login for Business | JavaScript SDK and embedded browser login on, only `https://app.bitemybills.tech/` allowed |
| Embedded Signup configuration | **BiteMyBills WhatsApp**, id `1222136317141803`: Cloud API only, access never expires, the two permissions below. App id `1021849434037413`. Both ids are public |
| WhatsApp numbers | The company number, shown as unverified, with one linked account; and Meta's test number |
| Payment method | None on the messaging account that was opened |

Meta sends real webhooks only after the app is **published**. Until then only test events from its dashboard arrive.

## Checklist

### Only you can do

1. Sign in to Facebook, with two-factor authentication and any security check.
2. Accept Meta's developer, WhatsApp and Tech Provider terms.
3. Done: [verify Cubixmet's business](https://developers.facebook.com/documentation/business-messaging/whatsapp/solution-providers/get-started-for-tech-providers):
   legal name, address, phone, email, website, and perhaps documents. App Review cannot start before this.
4. Choose a phone number for Cubixmet's own tests, and enter its code.
5. Submit App Review, and access verification later for the higher limit.
6. Approve the privacy policy, the terms and how long messages are kept, with legal advice on Indian law.
7. Put the app secret into the server's `.env` yourself. It must not go through chat.

### Can be set up in the browser together

1. Check the Cubixmet page, business portfolio, its verification state and who has access.
2. Done: the app with the use case **Connect with customers through WhatsApp**. It is set to independent Tech Provider.
3. Basic settings. Done: category, privacy policy, terms, data deletion. Left: icon, app domain.
4. Done: Facebook Login for Business: turn on client, web and JavaScript SDK login, HTTPS and strict mode. Allow
   `https://app.bitemybills.tech`.
5. Done: configuration with login variation **WhatsApp Embedded Signup**, product **Cloud API** only. Choose a token that does not
   expire; the ready-made template gives one of 60 days.
6. Only two permissions: `whatsapp_business_management` and `whatsapp_business_messaging`. Extra ones are a common reason
   for rejection.
7. Webhook address and fields, once our endpoint is live.
8. Claim a sandbox account to test the sign-up without a real restaurant.

### Needs code

1. Public privacy policy, terms and data deletion pages. Done: live since 25 December 2026 at `https://www.bitemybills.tech/legal/privacy`, `/legal/terms` and `/legal/data-deletion`. The text is in `bitemybill-builder` (`src/data/legal.tsx`).
2. Webhook endpoint. Meta checks it before it saves the address.
3. The connection, sending, templates, consent, logs and the settings page, as below.
4. Two recordings for App Review, one for each permission: a message sent and received, and a template created. Meta
   accepts recordings of its own tools, so review need not wait for our screens.

## Architecture

A new Django app, `apps/whatsapp`. Every table except the raw event has a restaurant and uses the same scoping as the rest.

| Table | Holds |
| --- | --- |
| `Connection` | Restaurant, business, Messaging account, WhatsApp account and phone number ids, encrypted token and PIN, state, quality, limit, last error. **A phone number id is unique**, so two restaurants can never share one |
| `Template` | Our library entry, language, Meta's id and state, reason for a rejection |
| `Automation` | Kind, on or off, template, delay |
| `Consent` | Phone, purpose (order updates, offers), the words agreed to, source, when given, when withdrawn |
| `Message` | Direction, phone, text, order, Meta's id (unique), state with times, price category, error. Append-only log |
| `WebhookEvent` | Raw event, hash (unique), processed or not, error. Removed after a short time |

### Connecting

1. The page asks our server for a one-time value tied to the user and restaurant, then opens Meta's window. The app id and
   configuration id are public; nothing secret reaches the browser.
2. Meta returns a code that lasts 30 seconds. The page sends it to our server at once.
3. The server exchanges the code, then **asks Meta which accounts the token covers**. Ids sent by the browser are never
   trusted: otherwise one restaurant could claim another's number.
4. It subscribes to webhooks, and registers the number with a new PIN. Numbers on the WhatsApp Business app are refused for now, see "Built so far".
5. States: not connected, connecting, needs a card, connected, needs attention, disconnected. Each step can be repeated.

Closing Meta's last screen with X gives ids but no code. The page then asks the person to connect again.

### Webhooks

One address for all restaurants: `/api/v1/webhooks/whatsapp/`.

- Check `X-Hub-Signature-256` on the raw body, as the Razorpay webhook does, and refuse everything while no secret is set.
- Save, answer 200, then process in Celery. Meta retries for 7 days, so the same event can arrive twice.
- The restaurant is found **only** by phone number id or Messaging account id. Unknown ids are logged and dropped.
- A state never goes backwards: "delivered" arriving after "read" changes nothing.
- Bodies reach 3 MB. Django's limit is 2.5 MB and nginx's is lower by default, so both need raising for this address.
- `account_update` reports removal, restriction and reconnection.

### Sending

- Orders never wait for WhatsApp. An event queues a message after the order is saved, in a queue of its own, so alerts and
  printing are not held up.
- Before each message: connected, automation on, template approved, consent given, not sent before for this event.
- Temporary errors are tried again with growing gaps. A refused token stops the queue of that restaurant only and alerts
  its owner.
- Old messages are dropped: "your order is ready" is useless an hour later.

### Secrets

- App secret, verify token and encryption key live in the server's `.env`. Tokens are encrypted in the database with a key
  of their own, not Django's, so that either can be changed alone.
- Tokens are never returned by an API, written to a log or shown to platform staff.

### Access

A new permission, `whatsapp`, for roles. Only owners connect or disconnect. Cubixmet's admin sees states and counts, not
the text of messages.

## Built so far

Built and tested on 25 December 2026 against a stand-in for Meta. On the live server since
25 December 2026, switched off until the secrets are added. Never tried with Meta itself.

- `apps/whatsapp`: `Connection` and `WebhookEvent`, encryption, sign-up, checks, webhook, and a sweep every 5 minutes.
- Staff web: **WhatsApp** page in the menu. Until the three secrets are on the server it says "not available yet".
- **Only chosen restaurants can connect.** `WHATSAPP_RESTAURANTS` in `.env` lists their address names (slugs), or `all`.
  Empty means nobody. A restaurant taken off the list keeps its number, and can still check or disconnect it.
- **Numbers in the WhatsApp Business app are refused for now.** Meta wants their chats and contacts copied within 24 hours,
  or the restaurant is cut off. That copy is not built, so the choice is switched off in Meta's window too.
- Messages from guests are **not kept** yet: only the time of the last one. The raw event is emptied once it is handled.
- "Connected" also means that Meta's own health check lets the number send.
- Restaurants that already exist keep their roles, so an owner must tick WhatsApp for a manager. New ones have it.

To switch it on:

1. `.env`: `python manage.py make_whatsapp_keys` for two values, and the app secret typed in by Cubixmet. Keep a copy of
   `WHATSAPP_TOKEN_KEY` outside the server: a database backup is useless without it, and the key must not lie beside it.
2. `WHATSAPP_RESTAURANTS`: start with our own test restaurant only.
3. Restart the API, worker and beat. nginx already allows 25 MB, and the migrations have run.
4. In Meta's app: that address, the verify token, and the fields `messages` and `account_update`.

## Order of work

| Step | Content | Needs |
| --- | --- | --- |
| 1 | Legal pages; Cubixmet portfolio, app, business verification | Your sign-in |
| 2 | Webhook, connection, token storage, one test number of our own | App from step 1 |
| 3 | App Review | Verified business |
| 4 | Connect WhatsApp page, tested with the sandbox account | Step 2 |
| 5 | Order confirmed, ready, out for delivery and bill; consent; log | Step 4 |
| 6 | One pilot restaurant, then the others | Step 3 approved |
| 7 | Replies in the app, reminders, then offers | Pilot running well |

Offers come last: they cost most, need separate consent, and complaints lower the restaurant's limit.

## Decided

Confirmed on 24 December 2026. The website's legal pages promise these, so the code and our daily work must keep them.

- The Meta app is shown as **Cubixmet**, with the Cubixmet symbol (`kot/brand/cubixmet-meta-icon.png`).
- Restaurants pay Meta directly.
- The text of messages is deleted after 90 days. **Needs a daily task.**
- A guest who replies STOP gets no more messages. **Needs code, before the first restaurant.**
- Access keys are encrypted, and one restaurant never sees another's messages.
- Deletion requests: confirmed in 7 days, done in 30, gone from backups 90 days later. **By hand until we build it.**
- Website enquiries are deleted after 24 months. **By hand until we build it.**
- Closing an account returns unused wallet money within 30 days, after anything owed.

## Open decisions

1. Do we charge for this module, and is it part of a plan?
2. How long do we keep delivery records without the text? Suggested: a year. The privacy policy must then say so.
