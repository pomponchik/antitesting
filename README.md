![logo](https://raw.githubusercontent.com/pomponchik/antitesting/main/docs/assets/logo_2.png)

[![Downloads](https://static.pepy.tech/badge/antitesting/month)](https://pepy.tech/project/antitesting)
[![Downloads](https://static.pepy.tech/badge/antitesting)](https://pepy.tech/project/antitesting)
[![codecov](https://codecov.io/gh/pomponchik/antitesting/graph/badge.svg?token=jHPEZfRrjC)](https://codecov.io/gh/pomponchik/antitesting)
[![Test-Package](https://github.com/pomponchik/antitesting/actions/workflows/tests_and_coverage.yml/badge.svg)](https://github.com/pomponchik/antitesting/actions/workflows/tests_and_coverage.yml)
[![Hits-of-Code](https://hitsofcode.com/github/pomponchik/antitesting?branch=main)](https://hitsofcode.com/github/pomponchik/antitesting/view?branch=main)
[![Python versions](https://img.shields.io/pypi/pyversions/antitesting.svg)](https://pypi.python.org/pypi/antitesting)
[![PyPI version](https://badge.fury.io/py/antitesting.svg)](https://badge.fury.io/py/antitesting)
[![Checked with mypy](http://www.mypy-lang.org/static/mypy_badge.svg)](http://mypy-lang.org/)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)


There are standard ways to temporarily disable individual tests. As an example, using of the [`pytest.mark.skip`](https://docs.pytest.org/en/latest/how-to/skipping.html#skipping-test-functions) decorator. This plugin adds a new way to do this by extending the standard features of Pytest. Now you can put the names of the disabled tests in a separate file, and then correct and supplement them without going into the source code of the tests.

Install the plugin:

```bash
pip install antitesting
```

Create one or more files containing the names of the tests that you want to disable. In our example, this will be a file `disabled_tests.txt` containing the text like this:

```
test_1
test_2 : 12.12.2012
test_3 : 12.12.2025
test_4 : 13.12.2025 # fix after test_3
```

Finally, add these lines to the file `conftest.py`:

```python
import antitesting  # If you use static type analyzers like mypy, importing using the expression "from antitesting import antitesting" is more suitable for you.

antitesting("disabled_tests.txt")
```

Pytest reports the tests listed in `disabled_tests.txt` as skipped. A function name matches every test with that name across files, including all parameter combinations. To skip a particular parameter combination, use its name as shown by pytest, such as `test_1[case]`.

Dates use the format `DD.MM.YYYY`. The date in an entry is the last day the test is skipped. An entry without a date disables the test indefinitely. Pass several filenames as separate arguments to `antitesting()` to combine them. When the same entry occurs more than once, the latest date wins, with an indefinite ban taking precedence. Use `#` for comments outside parameter IDs.

During a full collection, an entry with an unknown test name raises an error. When you target a file or node ID or use a pytest selection filter, the list applies to the tests in that selection.

A subproject with its own collection root validates names from its local lists. Entries inherited from a parent `conftest.py` or its declared plugins apply to any matching tests collected in the subproject.

With `--pyargs`, a `testpaths` entry such as `tests` can name an importable package. An explicit filesystem selection is treated as selective when `testpaths` contains such an entry. The spelling `./tests` identifies a filesystem path.
