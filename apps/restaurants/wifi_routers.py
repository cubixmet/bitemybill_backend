"""How each kind of router can open the restaurant's page when a guest joins the Wi-Fi.

We never sign in to a router or keep its password. A module here only says what to set, and gives the files to put
there. To support another router, add a class and list it in ROUTERS. Checked against the makers' own documentation in
December 2026, see docs/wifi-portal.md.
"""

from dataclasses import asdict, dataclass
from html import escape
from urllib.parse import quote


@dataclass(frozen=True)
class Place:
    """The addresses that a guide needs."""

    page: str  # the restaurant's Wi-Fi page
    notice: str  # what DHCP option 114 points at
    hosts: tuple  # sites that must open before the guest is connected


@dataclass
class Guide:
    code: str
    name: str
    opens: str  # "auto", "after" the router's own page, "notice" or "qr"
    summary: str
    steps: list
    limits: list
    commands: str = ""
    undo: str = ""
    files: list = None
    wants_address: bool = False


UNTRIED = "We followed the maker's documentation, but have not tried this on a real router yet. Try it on a guest network with one phone first."
OWN_NETWORK = "Use a separate guest network. Tills, printers and kitchen screens must stay on a network without a sign-in page."


class Router:
    code = name = ""
    wants_address = False

    def guide(self, place: Place) -> Guide:
        raise NotImplementedError

    def connect_url(self, address: str) -> str:
        """Where the page's Connect button leads. Empty when the router has its own button."""
        return ""


class QrOnly(Router):
    code, name = "none", "Any router (QR codes)"

    def guide(self, place):
        return Guide(
            self.code, self.name, "qr",
            "Works with every router and changes nothing on it. Guests scan one code to join the Wi-Fi and one to open the menu.",
            ["Print the poster below.", "Put it on the tables and at the entrance."],
            ["The menu does not open by itself. The guest scans the second code."],
        )  # fmt: skip


class MikroTik(Router):
    code, name = "mikrotik", "MikroTik (RouterOS 7 HotSpot)"
    wants_address = True

    def connect_url(self, address):
        return f"http://{address}/connect.html" if address else ""

    def guide(self, place):
        garden = "\n".join(f'/ip/hotspot/walled-garden/add dst-host={host} comment="BiteMyBills"' for host in place.hosts)
        return Guide(
            self.code, self.name, "auto",
            "Your page opens by itself. The guest can look at the menu there, and taps Connect to go online.",
            [
                "Make a guest network on the router, apart from the one your tills and printers use.",
                "Run /ip/hotspot/setup on that guest network, if it has no HotSpot yet.",
                "On the router, copy the folder hotspot to a new folder named bitemybills. On routers with a flash folder, make it inside flash.",
                "Put the two files below in the new folder. They replace login.html and add connect.html.",
                "Run the commands below. Change hsprof1 if your HotSpot profile has another name, and write flash/bitemybills if the folder is in flash.",
                "Write the HotSpot address of the router below, for example 10.5.50.1, and save.",
                "Forget the Wi-Fi on a phone, join again, and check that the page opens and Connect works.",
            ],
            [
                UNTRIED,
                OWN_NETWORK,
                "The commands replace the sign-in methods of that HotSpot profile. The first command saves the old settings.",
                "Phones may close the page when the guest goes online. Print the poster too, so they can open the menu again.",
                "Guests are online for 4 hours a day without an account. Change the two times to your own.",
            ],
            commands=(
                "/export file=before-bitemybills\n"
                f"{garden}\n"
                "/ip/hotspot/profile/set hsprof1 login-by=cookie,http-chap,trial trial-uptime-limit=4h "
                "trial-uptime-reset=1d html-directory-override=bitemybills"
            ),
            undo=(
                '/ip/hotspot/walled-garden/remove [find comment="BiteMyBills"]\n'
                '/ip/hotspot/profile/set hsprof1 login-by=cookie,http-chap html-directory-override=""'
            ),
            files=[{"name": "login.html", "text": self._login(place)}, {"name": "connect.html", "text": self._connect(place)}],
            wants_address=True,
        )  # fmt: skip

    HEAD = '<!doctype html>\n<html>\n<head>\n<meta charset="utf-8">\n<meta name="viewport" content="width=device-width, initial-scale=1">\n<title>Wi-Fi</title>\n'

    def _login(self, place):
        """Sends the guest to the page. After a failed sign-in it stays, or the guest would go round in circles."""
        page = escape(f"{place.page}?at=router")
        return (
            f"{self.HEAD}$(if error)$(else)<meta http-equiv=\"refresh\" content=\"0; url={page}\">$(endif)\n"
            '</head>\n<body style="font-family:sans-serif;text-align:center;padding:2em">\n'
            "$(if error)<p>The Wi-Fi could not connect you: $(error)</p>$(endif)\n"
            f'<p><a href="{page}">Open the menu</a></p>\n</body>\n</html>\n'
        )

    def _connect(self, place):
        """Starts the router's own trial access. The address of the device is filled in and used by the router only."""
        back = quote(f"{place.page}?online=1", safe="")
        link = f"$(link-login-only)?dst={back}&amp;username=T-$(mac-esc)"
        return (
            f"{self.HEAD}$(if trial == yes)<meta http-equiv=\"refresh\" content=\"0; url={link}\">$(endif)\n"
            '</head>\n<body style="font-family:sans-serif;text-align:center;padding:2em">\n'
            f"$(if trial == yes)<p><a href=\"{link}\">Connect to the internet</a></p>\n"
            "$(else)<p>Free Wi-Fi is not available for this device right now. Please ask our staff.</p>$(endif)\n"
            f'<p><a href="{escape(place.page)}">Open the menu</a></p>\n</body>\n</html>\n'
        )


class UniFi(Router):
    code, name = "unifi", "UniFi (Hotspot portal)"

    def guide(self, place):
        return Guide(
            self.code, self.name, "after",
            "UniFi shows its own sign-in page first. Your page opens after the guest signs in there.",
            [
                "In UniFi Network, open Settings > WiFi and choose or make a guest Wi-Fi.",
                "Under Application, choose Hotspot, then Captive Portal.",
                "Open Clients > Hotspot > Landing Page. Choose how guests sign in, and add your logo and colours.",
                f"Where your version has a setting for the page to open after sign-in, enter {place.page}?online=1",
                "Forget the Wi-Fi on a phone, join again, and check that the page opens.",
            ],
            [
                UNTRIED,
                OWN_NETWORK,
                "The setting for the page after sign-in has another name in some versions. If yours has none, use the poster too.",
                "Phones may close the window when the guest goes online, before your page opens. Print the poster too.",
                "Showing your page before the sign-in needs a key to your UniFi console and a connection to it from outside. That is not part of this version.",
            ],
        )  # fmt: skip


class Omada(Router):
    code, name = "omada", "TP-Link Omada (portal)"

    def guide(self, place):
        return Guide(
            self.code, self.name, "after",
            "Omada shows its own sign-in page first. Your page opens after the guest signs in there.",
            [
                "In the Omada controller, open the portal settings of your site and add a portal for the guest Wi-Fi.",
                "Choose how guests sign in.",
                f"Under Landing Page, choose the promotional address and enter {place.page}?online=1",
                "Forget the Wi-Fi on a phone, join again, and check that the page opens.",
            ],
            [
                UNTRIED,
                OWN_NETWORK,
                "Phones may close the window when the guest goes online, before your page opens. Print the poster too.",
                "Names of menus differ between controller versions. Home routers from TP-Link do not have this portal.",
            ],
        )  # fmt: skip


class AndroidNotice(Router):
    code, name = "option114", "Router with DHCP option 114 (Android notice)"

    def guide(self, place):
        return Guide(
            self.code, self.name, "notice",
            "Internet works as usual. Android 11 and later can show a notice that opens your page.",
            [
                "Open the DHCP settings of the guest network on the router.",
                f"Add option 114 as text, with this value: {place.notice}",
                "Join with an Android phone and look for the notice, or open the details of the network.",
            ],
            [
                UNTRIED,
                "iPhones and laptops show nothing. Use the poster for them.",
                "Do not use this together with a sign-in page. It tells phones that there is none, and iPhones with iOS 27 were reported to stop opening the sign-in page.",
            ],
        )  # fmt: skip


ROUTERS = {router.code: router for router in (QrOnly(), MikroTik(), UniFi(), Omada(), AndroidNotice())}


def router_for(code) -> Router:
    return ROUTERS.get(code) or ROUTERS["none"]


def guides(place) -> list:
    return [asdict(router.guide(place)) for router in ROUTERS.values()]
