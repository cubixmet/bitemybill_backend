import importlib.util
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.core.management import call_command

from apps.restaurants.models import Restaurant


@pytest.mark.django_db
def test_every_active_restaurant_has_an_address():
    Restaurant.objects.create(name="Open", slug="open-shop")
    Restaurant.objects.create(name="Gone", slug="gone-shop", is_archived=True)
    out = StringIO()
    call_command("storefront_hosts", stdout=out)
    assert out.getvalue().split() == ["open-shop-app.bitemybills.tech"]


@pytest.fixture
def https(tmp_path, monkeypatch):
    path = Path(__file__).resolve().parents[2] / "deploy/storefront_https.py"
    spec = importlib.util.spec_from_file_location("storefront_https", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for name in ("SITES", "STATE", "CERTS"):
        monkeypatch.setattr(module, name, tmp_path / name)
    module.CERTS.mkdir()
    module.shops, module.calls, module.broken = [], [], set()

    def run(*command, **options):
        module.calls.append(command[0])
        bad = command[0] in module.broken
        if command[0] == "certbot" and not bad:
            folder = module.CERTS / command[command.index("-d") + 1]
            folder.mkdir()
            (folder / "fullchain.pem").touch()
        return SimpleNamespace(returncode=int(bad), stdout="\n".join(module.shops), stderr="")

    monkeypatch.setattr(module, "run", run)
    module.sites = lambda: sorted(f.name for f in module.SITES.glob("*.conf"))
    return module


A, B = "a-app.bitemybills.tech", "b-app.bitemybills.tech"


def test_new_shops_are_added_and_archived_ones_removed(https):
    https.shops = [A, B]
    assert https.main() == 0
    assert https.sites() == [f"{A}.conf", f"{B}.conf"]
    https.shops = [B]
    https.calls.clear()
    assert https.main() == 0
    assert https.sites() == [f"{B}.conf"]
    assert "certbot" not in https.calls
    https.calls.clear()
    assert https.main() == 0
    assert https.calls == ["sudo"]  # nothing to do: nginx is left alone


def test_nothing_is_removed_when_the_app_does_not_answer(https):
    https.shops = [A]
    https.main()
    https.broken = {"sudo"}
    assert https.main() == 1
    https.broken, https.shops = set(), []
    assert https.main() == 1
    assert https.sites() == [f"{A}.conf"]


def test_a_setup_nginx_refuses_is_put_back(https):
    https.shops = [A]
    https.main()
    before = (https.SITES / f"{A}.conf").read_text()
    https.shops, https.broken = [B], {"nginx"}
    https.calls.clear()
    assert https.main() == 1
    assert https.sites() == [f"{A}.conf"]
    assert (https.SITES / f"{A}.conf").read_text() == before
    assert "systemctl" not in https.calls


def test_a_failed_certificate_waits_and_strange_names_are_ignored(https):
    https.shops, https.broken = [A, "evil.com", "x;y-app.bitemybills.tech"], {"certbot"}
    https.main()
    https.main()
    assert https.calls.count("certbot") == 1
    assert https.sites() == []
