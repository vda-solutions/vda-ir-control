"""Admin gating of HTTP views."""

import inspect
from types import SimpleNamespace

import pytest
from homeassistant.exceptions import Unauthorized

from custom_components.vda_ir_control import api

# Mutating endpoints the kiosk remote card (non-admin "operator") must keep using.
OPERATOR_ENDPOINTS = {
    ("VDAIRMatrixRoutingView", "post"),
    ("VDAIRGroupPowerView", "post"),
    ("VDAIRSerialDeviceSendView", "post"),
    ("VDAIRGlobalChannelPresetsView", "put"),
}


def _views():
    for name, cls in inspect.getmembers(api, inspect.isclass):
        if cls.__module__ == api.__name__ and hasattr(cls, "url") and hasattr(cls, "requires_auth"):
            yield name, cls


def test_every_mutating_handler_is_admin_gated_except_operator_endpoints():
    seen_operator = set()
    gated = 0
    for name, cls in _views():
        for method in ("post", "put", "delete", "patch"):
            if method not in cls.__dict__:
                continue
            handler = cls.__dict__[method]
            if (name, method) in OPERATOR_ENDPOINTS:
                assert not hasattr(handler, "__wrapped__"), f"{name}.{method} must stay open"
                seen_operator.add((name, method))
            else:
                assert hasattr(handler, "__wrapped__"), f"{name}.{method} must require admin"
                gated += 1
    assert seen_operator == OPERATOR_ENDPOINTS
    assert gated > 0


def test_get_handlers_are_not_gated():
    for name, cls in _views():
        if "get" in cls.__dict__:
            assert not hasattr(cls.__dict__["get"], "__wrapped__"), f"{name}.get must stay open"


def test_logo_view_still_unauthenticated():
    assert api.VDAIRChannelLogoView.requires_auth is False


class _Dummy:
    called = False

    @api.admin_required
    async def post(self, request, thing_id=None):
        self.called = True
        return ("ok", thing_id)


@pytest.mark.asyncio
async def test_admin_allowed_and_args_passed_through():
    view = _Dummy()
    result = await view.post({"hass_user": SimpleNamespace(is_admin=True)}, thing_id="x")
    assert result == ("ok", "x")


@pytest.mark.asyncio
@pytest.mark.parametrize("user", [SimpleNamespace(is_admin=False), None])
async def test_non_admin_rejected_before_handler_runs(user):
    view = _Dummy()
    request = {"hass_user": user} if user is not None else {}
    with pytest.raises(Unauthorized):
        await view.post(request)
    assert view.called is False


@pytest.mark.asyncio
async def test_real_mutating_view_rejects_non_admin_but_operator_view_does_not():
    non_admin = {"hass_user": SimpleNamespace(is_admin=False)}

    # Admin-only: rejected immediately.
    with pytest.raises(Unauthorized):
        await api.VDAIRSerialDevicesView().post(non_admin)

    # Operator endpoint: never raises Unauthorized (it fails later on our fake
    # request, which is fine - that proves the gate is not in the way).
    with pytest.raises(Exception) as excinfo:
        await api.VDAIRSerialDeviceSendView().post(non_admin, "dev")
    assert not isinstance(excinfo.value, Unauthorized)
