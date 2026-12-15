import pytest

from backend.app.api.routes.groups import _permission_label
from backend.app.core.auth import _APIKEY_DENIED_PERMISSIONS
from backend.app.core.permissions import ALL_PERMISSIONS, DEFAULT_GROUPS, PERMISSION_CATEGORIES, Permission


@pytest.mark.parametrize(
    ("name", "value", "label"),
    [
        ("STOCK_ADJUST_READ", "stock_adjust:read", "View stock adjustment"),
        ("STOCK_ADJUST_WRITE", "stock_adjust:write", "Adjust stock in Zoho"),
    ],
)
def test_stock_adjust_permission_is_registered_and_administrators_only(name, value, label):
    perm = getattr(Permission, name)
    assert perm.value == value
    assert perm in ALL_PERMISSIONS
    assert perm in PERMISSION_CATEGORIES["Stock adjustment"]
    assert perm in _APIKEY_DENIED_PERMISSIONS
    assert _permission_label(perm) == label
    for group in ("Operators", "Viewers"):
        assert value not in DEFAULT_GROUPS[group]["permissions"]
