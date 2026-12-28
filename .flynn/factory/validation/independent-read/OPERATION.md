# Independent read of a change

A change is read by someone other than its author: another agent, on a different model from the one that wrote it. A security-relevant change (secrets, leases, spending, anything that runs commands or workflows) gets two such readers.

1. Read at the exact commit id under review, never at a branch name, and from a copy without secret files.
2. Check the change against its issue's acceptance criteria; confirm the new tests fail without the change.
3. Write FINAL or BLOCK, with file:line evidence for every finding.
4. Do not read stored logins, tokens or secret files to do the read.
