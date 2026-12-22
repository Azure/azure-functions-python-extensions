#  Copyright (c) Microsoft Corporation. All rights reserved.
#  Licensed under the MIT License.
import subprocess
import sys
import textwrap
import unittest
from unittest.mock import patch

from azurefunctions.extensions.http.fastapi import _uvicorn


def run_fresh(code):
    """Run *code* in a new interpreter, where uvicorn is not yet imported."""
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        capture_output=True, text=True)
    if result.returncode != 0:
        raise AssertionError(result.stderr)
    return result.stdout


class TestLazyUvicorn(unittest.TestCase):
    def test_extension_import_skips_uvicorn_cli(self):
        out = run_fresh("""
            import importlib.metadata, sys
            import azurefunctions.extensions.http.fastapi.web as web
            import uvicorn.config, uvicorn.server
            assert web.uvicorn is sys.modules["uvicorn"]
            assert web.uvicorn.Config is uvicorn.config.Config
            assert web.uvicorn.Server is uvicorn.server.Server
            skipped = ["uvicorn.main", "uvicorn.supervisors"]
            version = importlib.metadata.version("uvicorn").split(".")
            if tuple(map(int, version[:2])) >= (0, 50):
                # Older uvicorn imports click from config/server/logging too.
                skipped.append("click")
            print([name for name in skipped if name in sys.modules])
        """)
        self.assertEqual(out.strip(), "[]")

    def test_other_attributes_load_the_real_module(self):
        run_fresh("""
            import importlib.metadata, sys
            import azurefunctions.extensions.http.fastapi.web
            import uvicorn
            from uvicorn import run
            config, server = uvicorn.Config, uvicorn.Server
            from uvicorn.main import main, run as real_run
            assert run is real_run and uvicorn.run is real_run
            assert uvicorn.main is main
            assert uvicorn.__version__ == importlib.metadata.version("uvicorn")
            assert uvicorn.Config is config and uvicorn.Server is server
            try:
                uvicorn.does_not_exist
            except AttributeError:
                pass
            else:
                raise AssertionError("missing attribute did not raise")
        """)

    def test_reuses_an_already_imported_uvicorn(self):
        run_fresh("""
            import sys, uvicorn
            assert "uvicorn.main" in sys.modules
            from azurefunctions.extensions.http.fastapi import _uvicorn
            assert _uvicorn.load() is uvicorn
        """)

    def test_concurrent_first_access_waits_for_the_real_module(self):
        run_fresh("""
            import importlib.abc, sys, threading, time
            import azurefunctions.extensions.http.fastapi.web
            import uvicorn

            class SlowMain(importlib.abc.MetaPathFinder):
                def find_spec(self, name, path, target=None):
                    if name == "uvicorn.main":
                        time.sleep(0.3)
                    return None

            sys.meta_path.insert(0, SlowMain())
            results = []
            threads = [threading.Thread(
                target=lambda: results.append(callable(uvicorn.run)))
                for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            assert results == [True] * 4, results
        """)

    def test_failed_load_raises_every_time_until_it_succeeds(self):
        run_fresh("""
            import sys
            import azurefunctions.extensions.http.fastapi.web
            import uvicorn
            sys.modules["click"] = None
            for _ in range(2):
                try:
                    uvicorn.run
                except ImportError:
                    pass
                else:
                    raise AssertionError("broken load did not raise")
            del sys.modules["click"]
            sys.modules.pop("uvicorn.main", None)
            assert callable(uvicorn.run)
            assert "run" in dir(uvicorn)
        """)

    def test_partial_failure_falls_back_and_cleans_up(self):
        run_fresh("""
            import importlib, sys
            from azurefunctions.extensions.http.fastapi import _uvicorn
            for name in [n for n in sys.modules
                         if n == "uvicorn" or n.startswith("uvicorn.")]:
                del sys.modules[name]
            real = importlib.import_module

            def failing(name, *args):
                if name == "uvicorn.server":
                    raise RuntimeError("boom")
                return real(name, *args)

            _uvicorn.importlib.import_module = failing
            try:
                module = _uvicorn.load()
            finally:
                _uvicorn.importlib.import_module = real
            assert "uvicorn.main" in sys.modules
            assert sys.modules["uvicorn"] is module
            assert module.Config is sys.modules["uvicorn.config"].Config
            assert module.Server is sys.modules["uvicorn.server"].Server
            assert callable(module.run)
        """)

    def test_falls_back_to_a_normal_import_on_failure(self):
        saved = {name: module for name, module in sys.modules.items()
                 if name == "uvicorn" or name.startswith("uvicorn.")}
        for name in saved:
            del sys.modules[name]
        try:
            with patch.object(_uvicorn.importlib.util, "find_spec",
                              side_effect=ValueError("boom")):
                module = _uvicorn.load()
            self.assertIn("uvicorn.main", sys.modules)
            self.assertTrue(callable(module.run))
        finally:
            for name in [name for name in sys.modules
                         if name == "uvicorn" or name.startswith("uvicorn.")]:
                del sys.modules[name]
            sys.modules.update(saved)
