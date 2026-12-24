# Tests first, then the change

1. Write the tests for the change first and commit them alone. They must fail before the change; note how many.
2. Make the smallest change that turns them green, in a second commit.
3. The test suite, `ruff check`, `ruff format --check` and `pyright` run on the build machine your team uses for tests, at the exact commit id, never on a shared laptop.
4. Report both commit ids, the expected red count, and the pass and fail counts with where the log is kept. A check that could not run is NOT RUN, never passed.
5. A removed function, class or constant is named in a commit message line `Intentional-Delete: <name>`.
