"""Test bootstrap.

If Home Assistant is installed these tests use it as-is. If it is not (for
example on a Python version Home Assistant does not support), minimal stand-in
modules for the few ``homeassistant`` names the integration imports are
registered so that the pure logic under test can still be exercised. The
integration package ``__init__`` is skipped in that mode.
"""

import importlib.util
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    import homeassistant.core  # noqa: F401

    HAVE_HA = True
except Exception:  # noqa: BLE001
    HAVE_HA = False


if not HAVE_HA:

    class _Stub:
        def __init__(self, *args, **kwargs):
            pass

        def __init_subclass__(cls, **kwargs):
            pass

        def __class_getitem__(cls, item):
            return cls

    class _StubModule(types.ModuleType):
        __path__ = []

        def __getattr__(self, name):
            if name.startswith("__"):
                raise AttributeError(name)
            value = type(name, (_Stub,), {})
            setattr(self, name, value)
            return value

    class _StubFinder:
        def find_spec(self, fullname, path=None, target=None):
            if fullname == "homeassistant" or fullname.startswith("homeassistant."):
                return importlib.util.spec_from_loader(fullname, self)
            return None

        def create_module(self, spec):
            return _StubModule(spec.name)

        def exec_module(self, module):
            pass

    sys.meta_path.insert(0, _StubFinder())

    import homeassistant.core as _core  # type: ignore
    import homeassistant.exceptions as _exc  # type: ignore
    import homeassistant.components.http as _http  # type: ignore
    import homeassistant.helpers.update_coordinator as _uc  # type: ignore

    _core.callback = lambda fn: fn

    class Unauthorized(Exception):
        pass

    class HomeAssistantError(Exception):
        pass

    class ServiceValidationError(HomeAssistantError):
        pass

    _exc.Unauthorized = Unauthorized
    _exc.HomeAssistantError = HomeAssistantError
    _exc.ServiceValidationError = ServiceValidationError

    class HomeAssistantView:
        requires_auth = True

        def json(self, data, status_code=200):
            return (data, status_code)

    _http.HomeAssistantView = HomeAssistantView

    class DataUpdateCoordinator(_Stub):
        def __init__(self, hass, logger, name=None, update_interval=None):
            self.hass = hass

    _uc.DataUpdateCoordinator = DataUpdateCoordinator

    # Load the integration package without running its __init__.
    for pkg, path in (
        ("custom_components", ROOT / "custom_components"),
        ("custom_components.vda_ir_control", ROOT / "custom_components" / "vda_ir_control"),
    ):
        mod = types.ModuleType(pkg)
        mod.__path__ = [str(path)]
        sys.modules[pkg] = mod
