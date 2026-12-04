"""mt_pr.py: the commands agents call, as `merge.py [--project NAME] pr <command>`.

All of them are stubs that exit 1 with "not built" until their package fills them in.
"""
import argparse
import sys


def parser():
    p = argparse.ArgumentParser(prog='merge.py pr', description='Commands for agents working through PRs.')
    sub = p.add_subparsers(dest='cmd', required=True, metavar='COMMAND')
    s = sub.add_parser('open', help='push a builder commit as an agent/ branch and open a PR (not built)')
    s.add_argument('sha')
    s = sub.add_parser('status', help='print the state of a PR and its failed jobs (not built)')
    s.add_argument('number', nargs='?', type=int)
    for name, what in (('wait', 'wait until a PR lands, conflicts or fails'),
                       ('push', 'push new commits of the worktree branch to the PR'),
                       ('resolve', 'replay a conflicted PR locally and push the resolution'),
                       ('land', 'land a green PR from this machine')):
        s = sub.add_parser(name, help=f'{what} (not built)')
        s.add_argument('number', type=int)
    s = sub.add_parser('prune', help='list leftover agent branches and PRs; delete with --apply (not built)')
    s.add_argument('--apply', action='store_true')
    return p


def main(argv, core, project=None):
    a = parser().parse_args(argv)
    print(f'merge.py pr {a.cmd}: not built', file=sys.stderr)
    return 1
