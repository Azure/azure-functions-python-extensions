#  Copyright (c) Microsoft Corporation. All rights reserved.
#  Licensed under the MIT License.
"""Import uvicorn without running ``uvicorn/__init__.py`` up front.

uvicorn's ``__init__`` imports its command-line module, which pulls in click
and multiprocessing. The extension only needs ``Config`` and ``Server``, and
that extra import adds roughly 100-200 ms to every function app's cold start.

``load()`` registers the ``uvicorn`` package with only ``Config`` and
``Server`` loaded. The first access to any other attribute (``uvicorn.run``,
``uvicorn.__version__``, ...) runs the real ``__init__`` into the same module,
so user code sees the normal uvicorn module.
"""

import importlib
import importlib.util
import sys
import threading
from types import ModuleType

_EAGER = (("uvicorn.config", "Config"), ("uvicorn.server", "Server"))


def load() -> ModuleType:
    existing = sys.modules.get("uvicorn")
    if existing is not None:
        return existing
    before = set(sys.modules)
    try:
        return _load_lazily()
    except Exception:
        for name in set(sys.modules) - before:
            if name == "uvicorn" or name.startswith("uvicorn."):
                del sys.modules[name]
        return importlib.import_module("uvicorn")


def _load_lazily() -> ModuleType:
    spec = importlib.util.find_spec("uvicorn")
    if (spec is None or spec.loader is None
            or spec.submodule_search_locations is None):
        raise ImportError("uvicorn is not an importable package")
    module = importlib.util.module_from_spec(spec)
    loader = spec.loader
    lock = threading.RLock()
    state = {"initialized": False}

    def _initialize():
        # Other threads wait here, as they would for a real import; the
        # loading thread re-enters and sees the partially initialized module.
        with lock:
            if state["initialized"]:
                return
            state["initialized"] = True
            try:
                loader.exec_module(module)
            except BaseException:
                state["initialized"] = False
                raise

    def __getattr__(name):
        _initialize()
        if name in module.__dict__:
            return module.__dict__[name]
        raise AttributeError(
            f"module 'uvicorn' has no attribute {name!r}")

    def __dir__():
        _initialize()
        return sorted(module.__dict__)

    module.__getattr__ = __getattr__  # type: ignore[attr-defined]
    module.__dir__ = __dir__  # type: ignore[attr-defined]
    sys.modules["uvicorn"] = module
    for submodule, attribute in _EAGER:
        setattr(module, attribute,
                getattr(importlib.import_module(submodule), attribute))
    return module
