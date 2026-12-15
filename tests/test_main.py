import subprocess
import sys

from watchglass import __version__


def test_python_dash_m_watchglass():
    result = subprocess.run([sys.executable, "-m", "watchglass", "--version"], capture_output=True, text=True)
    assert result.returncode == 0
    assert __version__ in result.stdout


def test_importing_the_package_does_not_import_ctx_or_transfer():
    """__init__ used to eagerly import ctx and transfer, so every submodule's `from watchglass import
    platform` rode on a version-first ordering accident. The version lives in a leaf module now, and
    the re-exports are lazy: a bare `import watchglass` loads neither."""
    code = (
        "import sys, watchglass\n"
        "assert 'watchglass.ctx' not in sys.modules, 'ctx loaded eagerly'\n"
        "assert 'watchglass.transfer' not in sys.modules, 'transfer loaded eagerly'\n"
        "print(watchglass.__version__)\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert __version__ in result.stdout


def test_the_lazy_reexports_still_resolve_to_the_same_classes():
    code = (
        "from watchglass import Ctx, Ledger, TransferFailed\n"
        "from watchglass.ctx import Ctx as DirectCtx\n"
        "from watchglass.transfer import TransferFailed as DirectTransferFailed\n"
        "assert Ctx is DirectCtx and TransferFailed is DirectTransferFailed\n"
        "import watchglass\n"
        "assert watchglass.Ctx is DirectCtx\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_the_version_lives_in_a_leaf_module():
    from watchglass._version import __version__ as leaf

    assert leaf == __version__
