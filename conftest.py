import pytest


@pytest.fixture(autouse=True)
def no_push(settings):
    """Tests never call a real push service. Those about push call `deliver` themselves."""
    settings.PUSH_ENABLED = False
