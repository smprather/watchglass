"""The package version, in a leaf module with no imports.

pyproject.toml takes the version from here (hatch's code source), so a release bumps one place.
Keeping __version__ out of __init__ is what lets __init__ stay lazy: submodules that do
`from watchglass import platform` no longer depend on statement ordering inside __init__.
"""

__version__ = "2026.12.17"
