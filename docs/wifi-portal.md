# Guest Wi-Fi page

When a guest joins the restaurant's Wi-Fi, the restaurant's page opens with its menu, combos and offers. Checked against
the makers' documentation in December 2026.

## How it works

A router with a captive portal ("HotSpot", "guest portal") answers the check that every phone makes after joining. The
phone then opens a small sign-in window with the address that the router gives. **Only the router can do this.** Our
servers cannot open a page on a phone, and many home routers have no such function.

So the work is split:

| Part | Does | Where |
| --- | --- | --- |
| Our page | Shows the restaurant, whatever the router is | `https://{restaurant}-app.{domain}/wifi`, `routes/wifi.tsx` in the customer app |
| Settings | Texts, picture, colour, offer, router guide, QR poster | Online orders > Guest Wi-Fi in the staff app; `restaurants/current/wifi/` |
| Router module | Steps, commands and files for one kind of router | `apps/restaurants/wifi_routers.py` |

We never sign in to a router, never change one, and keep no router or Wi-Fi password.

## Routers

| Router | What the guest gets | Basis |
| --- | --- | --- |
| Any router | QR poster: one code joins the Wi-Fi, one opens the menu | Standard Wi-Fi QR text |
| MikroTik RouterOS 7 HotSpot | Our page opens first; Connect starts the router's trial access | [RouterOS manual](https://manual.mikrotik.com/docs/authentication-authorization-accounting/hotspot-captive-portal) |
| UniFi Hotspot | UniFi's own page first, ours after it | [Ubiquiti help](https://help.ui.com/hc/en-us/articles/115000166827-UniFi-Hotspots-and-Captive-Portals). The setting for the page after sign-in is described by others, not by Ubiquiti |
| TP-Link Omada | Omada's own page first, ours after it | Menu names not checked in TP-Link's documentation |
| DHCP option 114 | Android 11+: a notice that opens our page. Nothing is blocked | [Android](https://developer.android.com/about/versions/11/features/captive-portal), RFC 8908 and 8910 |

**None of these was tried on a real router yet.** MikroTik was tried with a stand-in that fills in our files as the
manual describes, and with the real sign-in window of Android 17.

Not included yet:

- **UniFi with our page first** ([External Portal Server](https://help.ui.com/hc/en-us/articles/31228198640023-Authorize-Hotspot-Guests-from-an-External-Portal)).
  It needs an API key of the restaurant's UniFi console, kept safely, and a connection from our server to that console.
- **OpenWrt with openNDS** ([documentation](https://opennds.readthedocs.io/en/stable/config.html)). Its ready-made page
  has no documented setting to open ours afterwards. It needs a theme script on the router, or a signed answer from us (FAS).

To add a router, write a class in `wifi_routers.py` and list it in `ROUTERS`. The settings page shows it by itself.

## What phones and laptops do

- **The window closes when the guest is online.** Seen on Android 17. So See the menu comes before Connect, and the poster
  is needed to open the menu again.
- **The window is not a full browser.** It may keep nothing, and apps cannot be installed from it. The page is complete
  without scripts, and the app works when storage is blocked.
- **The first redirect is plain HTTP.** A router cannot redirect an HTTPS address without a certificate warning. Phones
  check with HTTP, so this works. Our own page is HTTPS.
- **Before Connect, only listed sites open** (the "walled garden"): the customer app, the API and the sites that hold
  pictures of dishes. When pictures move to a new site, the list on the router must be changed.
- **VPNs and private DNS** can stop the window. The poster still works.
- **Do not use DHCP option 114 with a sign-in page.** [An operator reports](https://developer.apple.com/forums/thread/862189)
  that iOS 27 then stops opening the window. Apple has not answered on the cause.

## Safe set-up

- Use a separate guest network. Tills, printers and kitchen screens must not be behind a sign-in page.
- The guide saves the router's settings first, and shows the commands to undo.
- Before offering public Wi-Fi, ask the internet provider which rules apply, for example on identifying guests and keeping
  records. We found no clear rule for restaurants in India and this page does not identify anybody.

## Guests' details

- Going online never needs a name or number. The address of the device stays in the router.
- Asking for offers is a separate form with a box to tick. We keep the words that the guest agreed to and when. The list
  does not touch customer records, because anybody can type any number. Removing someone deletes them.
- Visits are only counted for each day. The counts are approximate.
