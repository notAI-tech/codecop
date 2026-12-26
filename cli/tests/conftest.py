"""The tests never use the developer's own CodeCop or GitHub sign-in or records: no keychain, no ~/.config/codecop, no
token or server from the shell, no state in the home directory, no gh sign-in (a test that wants GitHub puts a fake gh
first on PATH). Set before CodeCop is imported and inherited by every subprocess a test starts. A test that signs in
sets its own CODECOP_CONFIG_DIR, CODECOP_TOKEN or CODECOP_SERVER."""

import os
import tempfile

os.environ["PYTHON_KEYRING_BACKEND"] = "keyring.backends.null.Keyring"
os.environ["CODECOP_CONFIG_DIR"] = tempfile.mkdtemp(prefix="codecop-test-config-")
os.environ["CODECOP_STATE_DIR"] = tempfile.mkdtemp(prefix="codecop-test-state-")
os.environ["GH_CONFIG_DIR"] = tempfile.mkdtemp(prefix="codecop-test-gh-")
for name in ("CODECOP_TOKEN", "CODECOP_SERVER", "CODECOP_CORE_HOME", "GH_TOKEN", "GITHUB_TOKEN"):
    os.environ.pop(name, None)
