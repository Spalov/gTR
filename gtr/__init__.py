"""gTR by Gruzin."""

import sys
from importlib import import_module
from pathlib import Path

if sys.platform == "win32" and sys.flags.isolated and sys.flags.no_site:
    version = sys.version_info
    if (Path(sys.prefix) / f"python{version.major}{version.minor}._pth").is_file():
        # The portable runtime loads the bundled Win32 DLLs explicitly without site initialization.
        import_module("pywin32_bootstrap")

BETA_NUMBER = 8
BETA_FIX = 0
BETA_VERSION = (BETA_NUMBER, BETA_FIX)
STABLE_VERSION = "1.0.0"


def beta_label(number, fix=0):
    suffix = f" (Fix {fix})" if fix > 1 else " (Fix)" if fix else ""
    return f"Beta {number}{suffix}"


def beta_folder(number, fix=0):
    suffix = f"-Fix-{fix}" if fix > 1 else "-Fix" if fix else ""
    return f"gTR-Beta-{number}{suffix}"


__version__ = STABLE_VERSION or beta_label(*BETA_VERSION)
RELEASE_NAME = f"gTR-{STABLE_VERSION}" if STABLE_VERSION else beta_folder(*BETA_VERSION)
DISTRIBUTION_VERSION = STABLE_VERSION or f"{BETA_NUMBER}b{int(BETA_FIX)}"
