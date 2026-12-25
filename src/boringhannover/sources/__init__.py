"""Source registry: importing this package registers every source module."""

from __future__ import annotations

import importlib
import logging
import pkgutil
import re
from pathlib import Path

from boringhannover.sources.base import (
    BaseSource,
    get_all_sources,
    register_source,
    unregister_module,
)


__all__ = [
    "IMPORT_FAILURES",
    "BaseSource",
    "declared_sources",
    "discover_sources",
    "get_all_sources",
    "get_import_failures",
    "register_source",
]

logger = logging.getLogger(__name__)

# Source modules that failed to import, by module name relative to this
# package. A failed import means the source never registered, so it cannot
# report an outcome of its own; aggregation reports these instead.
IMPORT_FAILURES: dict[str, Exception] = {}


def discover_sources() -> int:
    """Auto-import all source modules to trigger registration.

    Scans subdirectories (cinema, concerts, festivals, sports) and imports
    all Python modules found, which triggers the @register_source decorator.

    Returns:
        Number of source modules discovered.
    """
    package_dir = Path(__file__).parent
    discovered = 0

    # Define subdirectories to scan for sources
    source_types = [
        "cinema",
        "concerts",
        "festivals",
        "sports",
    ]

    for subdir in source_types:
        subdir_path = package_dir / subdir
        if not subdir_path.exists():
            continue

        # Import all modules in the subdirectory
        for module_info in pkgutil.iter_modules([str(subdir_path)]):
            if module_info.name.startswith("_"):
                continue  # Skip private modules

            module_name = f"boringhannover.sources.{subdir}.{module_info.name}"
            try:
                importlib.import_module(module_name)
                discovered += 1
                logger.debug("Discovered source module: %s", module_name)
            except Exception as exc:
                # One broken module must not take every other source down with
                # it; a missing critical source is refused at publication.
                discarded = unregister_module(module_name)
                logger.warning(
                    "Failed to import source %s: %s%s",
                    module_name,
                    exc,
                    f" (discarded registrations: {', '.join(discarded)})"
                    if discarded
                    else "",
                )
                IMPORT_FAILURES[f"{subdir}.{module_info.name}"] = exc

    logger.debug("Discovered %d source modules", discovered)
    return discovered


def get_import_failures() -> dict[str, Exception]:
    """Return the source modules that failed to import, by relative name."""
    return dict(IMPORT_FAILURES)


def declared_sources(module: str) -> list[str]:
    """Return the names a source module registers, read from its text.

    A module that failed to import registered nothing, so its file is the only
    record of which sources were not read. ``module`` is relative to this
    package, as in IMPORT_FAILURES.
    """
    path = Path(__file__).parent.joinpath(*module.split(".")).with_suffix(".py")
    return re.findall(
        r"""^@register_source\(\s*["']([^"']+)["']""",
        path.read_text(encoding="utf-8", errors="replace"),
        re.MULTILINE,
    )


# Auto-discover sources on package import
discover_sources()
