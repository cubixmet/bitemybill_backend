"""The Wi-Fi page: one per restaurant, open to guests, and the files and commands for each router."""

import io
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from django.core.cache import cache
from django.utils import timezone
from PIL import Image
from rest_framework.test import APIClient

from apps.accounting.test_money_flow import API, _shop
from apps.accounting.test_people_and_bills import _as, _get, _post
from apps.customers.models import RestaurantCustomer
from apps.menu.models import ComboComponent, MenuItem
from apps.restaurants.models import WifiGuest, WifiPortalDay
from apps.restaurants.wifi import WifiThrottle
from apps.restaurants.wifi_routers import ROUTERS

pytestmark = pytest.mark.django_db
WIFI = "/restaurants/current/wifi/"


@pytest.fixture
def shop():
    cache.clear()
    return _shop("Wifi One")


def _save(s, expect=200, api=None, **body):
    res = (api or s.api).patch(f"{API}{WIFI}", body, format="json")
    assert res.status_code == expect, res.data
    return res.data


def _guest(s, path="", body=None, expect=200):
    url, api = f"{API}/storefront/{s.restaurant.slug}/wifi/{path}", APIClient()
    res = api.get(url) if body is None else api.post(url, body, format="json")
    assert res.status_code == expect, getattr(res, "data", res)
    return res


def _router(text, **values):
    """Fills in a page the way the RouterOS manual describes it. Conditions compare without quotes."""

    def choose(found):
        name, _, wanted = found[1].partition(" == ")
        value = values.get(name.replace("-esc", ""), "")
        yes, _, no = found[2].partition("$(else)")
        return yes if (value == wanted if wanted else value) else no

    text = re.sub(r"\$\(if ([^)]*)\)(.*?)\$\(endif\)", choose, text, flags=re.S)
    text = text.replace("$(mac-esc)", values.get("mac", "").replace(":", "%3A"))
    return re.sub(r"\$\(([a-z-]+)\)", lambda found: values.get(found[1], ""), text)


def _jump(page):
    found = re.search(r'http-equiv="refresh" content="0; url=([^"]+)"', page)
    return found and found[1].replace("&amp;", "&")


def test_the_page_is_off_until_the_restaurant_switches_it_on(shop):
    assert _guest(shop).data == {"enabled": False, "name": shop.restaurant.name}
    _guest(shop, "visits/", {"event": "opened"}, 404)
    _save(shop, is_enabled=True, headline="Hello", offer_title="Free tea", color="#AA3300")
    seen = _guest(shop).data
    assert (seen["enabled"], seen["headline"], seen["offer_title"], seen["color"]) == (True, "Hello", "Free tea", "#aa3300")
    assert seen["connect_url"] == ""  # no router chosen, so no button that leads nowhere


def test_each_restaurant_has_its_own_page(shop):
    other = _shop("Wifi Two")
    _save(shop, is_enabled=True, headline="One")
    _save(other, is_enabled=True, headline="Two", ask_contact=True)
    assert (_guest(shop).data["headline"], _guest(other).data["headline"]) == ("One", "Two")
    assert _get(shop, WIFI)["url"] != _get(other, WIFI)["url"]
    _guest(other, "contact/", {"name": "Anu", "phone": "9000011111", "agree": True}, 201)
    assert _get(shop, f"{WIFI}guests/") == []
    pk = _get(other, f"{WIFI}guests/")[0]["id"]
    assert shop.api.delete(f"{API}{WIFI}guests/{pk}/").status_code == 404
    assert other.api.delete(f"{API}{WIFI}guests/{pk}/").status_code == 204


def test_combos_on_the_page_are_only_the_ones_for_sale(shop):
    juice = MenuItem.objects.create(restaurant=shop.restaurant, name="Juice", price=60)
    for name, on in (("Lunch", True), ("Old", False)):
        combo = MenuItem.objects.create(restaurant=shop.restaurant, name=name, price=130, is_combo=True, is_available=on)
        for dish in (shop.meal, juice):
            ComboComponent.objects.create(combo=combo, item=dish)
    _save(shop, is_enabled=True)
    assert [(c["name"], str(c["saving"])) for c in _guest(shop).data["combos"]] == [("Lunch", "30.00")]
    _save(shop, show_combos=False)
    assert _guest(shop).data["combos"] == []


def test_mikrotik_files_open_the_page_and_connect_without_telling_us_the_device(shop):
    assert "router_address" in _save(shop, 400, is_enabled=True, router="mikrotik")
    for wrong in ("http://10.5.50.1", "10.5.50.1/x", "a b", "x;y", 'x"y'):
        _save(shop, 400, router_address=wrong)
    data = _save(shop, is_enabled=True, router="mikrotik", router_address="10.5.50.1")
    guide = next(g for g in data["routers"] if g["code"] == "mikrotik")
    login, connect = (f["text"] for f in guide["files"])
    page = data["url"]

    assert _jump(_router(login)) == f"{page}?at=router"
    stuck = _router(login, error="user has reached uptime limit")
    assert _jump(stuck) is None and "reached uptime limit" in stuck  # no going round in circles

    assert _guest(shop).data["connect_url"] == "http://10.5.50.1/connect.html"
    local = {"trial": "yes", "mac": "52:54:09:80:02:01", "link-login-only": "http://10.5.50.1/login"}
    link = urlsplit(_jump(_router(connect, **local)))
    assert f"{link.scheme}://{link.netloc}{link.path}" == "http://10.5.50.1/login"
    assert parse_qs(link.query) == {"dst": [f"{page}?online=1"], "username": ["T-52:54:09:80:02:01"]}
    refused = _router(connect, **{**local, "trial": "no"})
    assert _jump(refused) is None and "ask our staff" in refused

    assert "$(mac" not in login  # the device's address never leaves the router
    for host in (shop.restaurant.pwa_host, "testserver"):
        assert f"dst-host={host} " in guide["commands"]


def test_a_picture_address_cannot_put_a_command_into_the_router(shop):
    MenuItem.objects.filter(pk=shop.meal.pk).update(image_url='https://img.example.com/a.jpg')
    MenuItem.objects.create(restaurant=shop.restaurant, name="Bad", price=1, image_url='https://x"\n/system/reset;/a.jpg')
    commands = next(g for g in _get(shop, WIFI)["routers"] if g["code"] == "mikrotik")["commands"]
    assert "dst-host=img.example.com " in commands and "reset;" not in commands


def test_every_router_has_a_complete_guide(shop):
    data = _get(shop, WIFI)
    assert [g["code"] for g in data["routers"]] == list(ROUTERS)
    for guide in data["routers"]:
        assert guide["opens"] in ("auto", "after", "notice", "qr") and guide["steps"] and guide["limits"]
    _save(shop, 400, router="toaster")


def test_the_android_notice_never_says_the_network_is_closed(shop):
    assert _guest(shop, "notice/").json() == {"captive": False}
    _save(shop, is_enabled=True, router="option114")
    res = _guest(shop, "notice/")
    assert res["Content-Type"] == "application/captive+json"
    assert res.json() == {"captive": False, "venue-info-url": f"{shop.restaurant.pwa_url}/wifi"}
    _save(shop, router="mikrotik", router_address="10.5.50.1")
    assert _guest(shop, "notice/").json() == {"captive": False}


def test_a_guest_can_ask_for_offers_but_cannot_change_a_customer(shop):
    known = RestaurantCustomer.objects.create(restaurant=shop.restaurant, name="Real Name", phone="9000022222")
    ask = {"name": "Prank", "phone": "+91 90000 22222", "agree": True}
    _save(shop, is_enabled=True)
    _guest(shop, "contact/", ask, 404)  # the restaurant does not ask
    _save(shop, ask_contact=True)
    _guest(shop, "contact/", {**ask, "agree": False}, 400)
    _guest(shop, "contact/", {**ask, "phone": "12345"}, 400)
    first = _guest(shop, "contact/", ask, 201).data
    assert _guest(shop, "contact/", {**ask, "name": "Again"}, 201).data == first
    known.refresh_from_db()
    assert known.name == "Real Name" and RestaurantCustomer.objects.filter(restaurant=shop.restaurant).count() == 1
    saved = WifiGuest.objects.get()
    assert (saved.name, saved.phone) == ("Prank", "9000022222") and shop.restaurant.name in saved.agreed_to


def test_visits_are_counted_and_a_full_house_is_not_blocked(shop, monkeypatch):
    _save(shop, is_enabled=True)
    for event in ["opened"] * 80 + ["connected"] * 3 + ["menu"]:
        _guest(shop, "visits/", {"event": event}, 204)
    _guest(shop, "visits/", {"event": "is_enabled"}, 400)
    day = WifiPortalDay.objects.get()
    assert (day.opened, day.connected, day.menu) == (80, 3, 1)
    assert _get(shop, WIFI)["last_30_days"] == {"opened": 80, "connected": 3, "menu": 1, "guests": 0}
    monkeypatch.setattr(WifiThrottle, "parse_rate", lambda self, rate: (1, 3600))
    cache.clear()
    _guest(shop, "visits/", {"event": "menu"}, 204)
    _guest(shop, "visits/", {"event": "menu"}, 429)


def test_the_cover_picture_is_made_small_and_loses_its_hidden_details(shop):
    raw, exif = io.BytesIO(), Image.Exif()
    exif[0x010E] = "at my home"
    Image.new("RGB", (4000, 2000), "red").save(raw, "JPEG", exif=exif)
    put = lambda data: shop.api.put(f"{API}{WIFI}cover/", {"image": io.BytesIO(data)}, format="multipart")  # noqa: E731
    assert put(b"not a picture").status_code == 400
    assert put(raw.getvalue()).status_code == 200
    _save(shop, is_enabled=True)
    assert "/wifi/cover/?v=" in _guest(shop).data["cover"]
    seen = Image.open(io.BytesIO(_guest(shop, "cover/").content))
    assert seen.size == (1200, 600) and not seen.getexif()
    assert shop.api.delete(f"{API}{WIFI}cover/").status_code == 204
    _guest(shop, "cover/", expect=404)


def test_only_people_with_the_right_may_see_or_change_it(shop):
    waiter = _as(shop, "waiter")
    _save(shop, 403, api=waiter, headline="Mine")
    guest = WifiGuest.objects.create(restaurant=shop.restaurant, name="A", phone="9", agreed_to="x", agreed_at=timezone.now())
    assert waiter.get(f"{API}{WIFI}guests/").status_code == 200  # may see customers already
    assert waiter.delete(f"{API}{WIFI}guests/{guest.pk}/").status_code == 403
    assert _as(shop, "kitchen").get(f"{API}{WIFI}guests/").status_code == 403
    assert APIClient().get(f"{API}{WIFI}").status_code in (401, 403)
    manager = _as(shop, "manager")
    assert _save(shop, api=manager, headline="Ours")["headline"] == "Ours"
