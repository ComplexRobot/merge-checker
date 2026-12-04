# merge-checker

This action merges a pull request into its base branch in a scratch clone, lets Weave and Mergiraf try to settle the files git leaves in conflict, and fails the job when a conflict is left or a Python function or class name ends up defined twice.

```yaml
name: Pull request
on: pull_request
permissions:
  contents: read
jobs:
  merge-check:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0
      - uses: ComplexRobot/merge-checker@v1
  tests:
    needs: merge-check
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - run: make test
```
