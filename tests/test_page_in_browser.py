"""Run ui/browser/ in the installed Chrome, against the real service and the finished page.

Needs Node.js, Chrome, the packages in ui/ and a built page. Without them it is skipped, except
where BROWSER_TESTS=1 says that they must be there, as in the "page" check on GitHub.
"""

import os
import shutil
import subprocess

import pytest

from tests.test_whole_system import (  # noqa: F401  (the fixtures are used by name)
    PASSWORD, ROOT, University, loaded, provider,
)

UI = ROOT / "ui"
RUNNER = UI / "node_modules" / "@playwright" / "test" / "cli.js"


def test_the_page_works_in_a_real_browser(loaded, provider, tmp_path):  # noqa: F811
    missing = [
        name for name, there in (
            ("Node.js", shutil.which("node")), ("npm ci", RUNNER.is_file()),
            ("npm run build", (UI / "dist" / "index.html").is_file()),
        ) if not there
    ]
    if missing:
        assert os.environ.get("BROWSER_TESTS") != "1", f"missing: {missing}"
        pytest.skip(f"the page is not built here: {missing}")

    provider.mode = "good"
    university = University(shutil.copytree(loaded, tmp_path / "university"), provider)
    university.settings["PAGE_DIR"] = str(UI / "dist")
    university.start()
    try:
        done = subprocess.run(
            ["node", str(RUNNER), "test"], cwd=UI, timeout=240, capture_output=True, text=True,
            encoding="utf-8", env={
                **university.settings, "PAGE_PASSWORD": PASSWORD,
                # The browser accepts a protected cookie without encryption only from this name.
                "PAGE_ADDRESS": university.address.replace("127.0.0.1", "localhost"),
                "BROWSER_OUTPUT": str(tmp_path / "pictures"),
            },
        )
    finally:
        university.kill()
    assert done.returncode == 0, done.stdout[-6000:] + done.stderr[-2000:]
