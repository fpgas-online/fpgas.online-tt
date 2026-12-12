#!/usr/bin/env python3
"""Derive the Debian package version from ``git describe``.

Series tags are two-component, ``vX.Y`` (e.g. ``v0.1``; ``v0.0`` is the
convention for the root commit) -- this matches the repo's tag ruleset,
which only admits vX.Y-shaped tags. At tag ``vX.Y`` the version is ``X.Y``;
N commits later ``X.Y.postN``. Without such a tag there is no version: the
script fails, and with it the build. The version increments on every
commit, so each push publishes a new, upgradeable package with no manual
bump and no tag. All forms are valid Debian versions verbatim, and match
the ``hatch-vcs`` post-release scheme used elsewhere in the fpgas.online
rolling-release projects.

Usage:
    python3 packaging/deb-version.py   # print the version
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

# REPO normally points at this script's own checkout, but can be overridden
# (e.g. by tests) to point ``git`` at an arbitrary repo instead.
_DEFAULT_REPO = Path(__file__).resolve().parent.parent
_REPO_OVERRIDE = os.environ.get("DEB_VERSION_REPO")
REPO = Path(_REPO_OVERRIDE) if _REPO_OVERRIDE else _DEFAULT_REPO


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(REPO), *args],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def _fail(message: str) -> None:
    """Print a clear error to stderr and exit non-zero (no traceback noise)."""
    print(f"ERROR: {message}", file=sys.stderr)
    sys.exit(1)


def _is_shallow_repo() -> bool:
    """Best-effort shallow-clone detection.

    Returns False (i.e. "assume non-shallow") if the git binary is missing or
    too old to support ``--is-shallow-repository`` -- those situations are
    handled explicitly by the callers that actually need git to work.
    """
    try:
        return _git("rev-parse", "--is-shallow-repository") == "true"
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def version() -> str:
    """git-describe derived version: vX.Y.Z -> X.Y.Z, N commits later -> X.Y.Z.postN."""
    if _is_shallow_repo():
        _fail(
            "this is a shallow git clone (e.g. `git clone --depth 1`, or a CI "
            "checkout without full history). packaging/deb-version.py derives "
            "the package version from the full commit history (git describe), "
            "which a shallow clone does not have. Fix: use a full clone, e.g. `git "
            "fetch --unshallow`, or set `fetch-depth: 0` on the checkout step "
            "in the build workflow."
        )
    try:
        describe = _git("describe", "--tags", "--long", "--match", "v[0-9]*")
    except subprocess.CalledProcessError as e:
        # No count of the commits instead: it is a wrong version whenever a tag exists that was not fetched.
        _fail(
            f"git describe finds no version tag (vX.Y) in {REPO}: {e.stderr.strip()}. "
            "v0.0 is on the root commit: if it is missing here, run `git fetch --tags`."
        )
    except FileNotFoundError:
        _fail(
            "'git' executable not found on PATH; packaging/deb-version.py "
            "cannot derive a package version without it. Install git (and "
            "ensure it is on PATH) before running this script or the build."
        )
    m = re.match(r"^v(.+)-(\d+)-g[0-9a-f]+$", describe)
    if not m:
        _fail(f"git describe says {describe!r}, which is not vX.Y-<commits>-g<hash>")
    base, n = m.group(1), int(m.group(2))
    return base if n == 0 else f"{base}.post{n}"


def main() -> None:
    print(version())


if __name__ == "__main__":
    main()
