# Importing crawl4ai Loads the Developer's .env Into os.environ

## Problem

After one new unit test was added, eighteen unrelated tests failed in the full run and passed when run alone.
The failures were in Makefile dry runs and the cloud LLM guard: `LLM_CLOUD_ENABLED` was suddenly true, and `make` refused to run because profile variables were "set in the shell".

The new test was the first in the suite to import `crawl4ai`.
`crawl4ai` calls `load_dotenv()` at import time, which copies the repository's `.env` into `os.environ` for the rest of the process.
A clean checkout has no `.env`, so CI and a fresh worktree did not reproduce it.

## Rule

A test that imports `crawl4ai`, directly or through a function that imports it, wraps the import in `patch.dict(os.environ)` so the copied variables are removed afterwards.
Production code keeps importing `crawl4ai` lazily, inside the function that needs it.

## Detection

An order-dependent failure that names environment variables is a leak.
Find the first test after which the variable appears with a throwaway pytest plugin:

```python
def pytest_runtest_teardown(item):
    if "LLM_CLOUD_ENABLED" in os.environ:
        print("leak after", item.nodeid)
```

## Anti-pattern

Checking the failure against a clean worktree and calling it pre-existing.
The worktree has no `.env`, so it hides exactly this leak.
