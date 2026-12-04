# Silent merge errors

A silent merge error is a merge that exited 0 and later caused a failure: lines dropped or doubled by an automatic resolution, a test that stopped running because two builders used one name, a change that landed in the wrong place. A stop with a non-zero exit code is not one; that is the tool working.

For each one, record:

- the date, the project and the commits involved;
- what went wrong, with the evidence (`merge.py audit --commit <sha> --diff`);
- the corpus case that now reproduces it;
- what was changed in the tool so it cannot happen silently again.

No entries yet.
