# Adding or updating a Python package

`requirements.txt` holds an exact version and SHA-256 hashes for every package. Once a list contains hashes, pip refuses any package that has none, or whose file does not match. This protects against a file that was swapped after we chose it.

Run these steps in PowerShell from the project root. The example is `httpx` 0.29.0.

## 1. See what will change

```powershell
.\.venv\Scripts\python.exe -m pip install --dry-run "httpx==0.29.0"
```

The last line, `Would install ...`, names every package that is new or changes version. Do step 2 for each one. No such line means everything is already installed.

## 2. Print the lines with their hashes

```powershell
$name = "httpx"; $version = "0.29.0"
$files = (Invoke-RestMethod "https://pypi.org/pypi/$name/$version/json").urls
$hashes = $files | ForEach-Object { "    --hash=sha256:" + $_.digests.sha256 } | Sort-Object -Unique
(@("$name==$version") + $hashes) -join " \`n"
```

This prints the hash of every file in the release, so the same lines work on Windows and Linux.

In `requirements.txt`, replace the package's old lines with these, or add them in alphabetical order. Never copy the hash from a pip error message to make the error go away: that approves whatever file pip received.

## 3. Install and test

```powershell
.\.venv\Scripts\python.exe -m pip install --require-hashes -r requirements.txt
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m pytest -q
```

A package needed only on Linux does not show up on Windows. The Linux job on GitHub then fails and names it. Add it with step 2.

## The chat page's packages

`ui/package.json` names one exact version of each package, and `ui/package-lock.json` holds the hash of every file. To change one, for example `react`:

```powershell
cd ui
npm install --save-exact --ignore-scripts react@19.3.1
npm test
npm run build
npm audit
cd ..
```

`--ignore-scripts` stops a package from running a program of its own while it is installed. Commit both files. On GitHub, `.github/workflows/page.yml` installs exactly these packages, runs the page's tests, builds the page and lets the service deliver it. `tests/test_page_packages.py` fails if a version or a hash is missing.

## The vulnerability check

`.github/workflows/audit.yml` checks `requirements.txt`, `requirements-embeddings.txt` and `requirements-providers.txt` with `pip-audit` on every pull request, on every push to `main` and once a day. It fails when a listed version has a published vulnerability, so it can fail without any change here. The fix is to move to the repaired version that the report names. The same job checks the chat page's packages with `npm audit`.

`pip-audit` has its own list, `requirements-audit.txt`. Never install that list into `.venv`. To update it, use a separate environment:

1. Create it with `py -3.12 -m venv $env:TEMP\audit-env`.
2. Run step 1 with `& "$env:TEMP\audit-env\Scripts\python.exe"` and the new `pip-audit` version.
3. Do step 2 for each package it names, and put the lines in `requirements-audit.txt`.

GitHub stops scheduled runs in a public repository after 60 days without activity. The checks on pull requests continue.

## Updating a GitHub Action

Actions are pinned to a full commit hash, with the release in a comment. Take the hash from the action's own repository, and check that it belongs to the release you name:

```powershell
git ls-remote --tags https://github.com/actions/checkout "v7.0.1*"
```

If a line ending in `^{}` appears, use that hash. It is the commit; the other is only the tag.

`tests/test_supply_chain.py` fails if an action, a package or an install step loses its hash.
