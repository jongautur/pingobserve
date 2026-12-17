# SPDX-License-Identifier: AGPL-3.0-or-later
import subprocess
import sys
from pathlib import Path

from app.i18n import _, pick_language, set_language

ROOT = Path(__file__).resolve().parent.parent


def test_translation_and_fallback():
    set_language("is")
    assert _("Monitors") == "Vaktanir"
    assert _("{n} ago", n="5m") == "fyrir 5m"
    assert _("A string nobody translated") == "A string nobody translated"
    set_language("en")
    assert _("Monitors") == "Monitors"


def test_unknown_language_falls_back():
    set_language("xx")
    assert _("Monitors") == "Monitors"


def test_pick_language():
    assert pick_language("is", "en-US") == "is"
    assert pick_language(None, "is-IS,is;q=0.9,en;q=0.8") == "is"
    assert pick_language("xx", "de-DE,fr;q=0.5") == "en"


def test_catalogs_in_sync_with_source():
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "i18n.py"), "check"], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout
