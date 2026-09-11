import pytest
import os

@pytest.fixture(autouse=True)
async def _cleanup_keepalive():
    yield
    # Ensure shared-mem keeper doesn't leak / hang event loop.
    # Close keeper after each test that used shared-mem (no ARK_DB file override)
    # so next test gets a fresh isolated DB and pytest doesn't hang on exit.
    try:
        import ark_memory.app as appmod
        ka = getattr(appmod, "_keepalive", None)
        if ka is not None and not os.getenv("ARK_DB"):
            try:
                await ka.close()
            except Exception:
                pass
            appmod._keepalive = None
            appmod._keepalive_loop = None
    except Exception:
        pass
