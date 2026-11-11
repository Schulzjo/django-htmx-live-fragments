from importlib.util import find_spec

pytest_plugins = ["pytester", "tests.conformance"]

# The browser tests import Playwright, which only the `browser` dependency group installs.
collect_ignore = [] if find_spec("playwright") else ["browser"]
