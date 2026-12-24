# Bring main into a pull-request branch

1. `git fetch origin main`, then `git merge --no-ff origin/main`. Do not rebase a branch that is already pushed.
2. Resolve any conflict, then check that the pull request's own diff against main is unchanged (`git diff origin/main...HEAD | git patch-id --stable` before and after the merge). THREE dots: with two dots, before the merge the diff also contains the reverse of main's new commits, so the ids differ even for a clean merge.
3. Run the test-first checks again at the new commit before pushing.
