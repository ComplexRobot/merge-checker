"""mt_ci.py: the commands the PR workflows call, as `merge.py ci <command>`.

`ci merge` is built; its core is `ci_merge` in merge.py. The other commands are stubs that exit 1
with "not built" until their packages fill them in.
"""
import argparse
import os
import sys

NOT_BUILT = {
    'dispatch-tests': 'start the test workflows on a candidate branch and wait for them',
    'queue': 'send the first stale agent PR through the full check',
    'prune': 'delete leftover agent branches and close abandoned PRs',
}


def parser():
    p = argparse.ArgumentParser(prog='merge.py ci', description='Commands for the PR workflows.')
    sub = p.add_subparsers(dest='cmd', required=True, metavar='COMMAND')
    m = sub.add_parser('merge', help='replay a PR onto main and build the one commit K that would land',
                       description='Replay the change of HEAD (base..HEAD, base = the merge base of MAIN and '
                                   'HEAD) onto MAIN in a scratch clone and build K: one parent MAIN, the tree '
                                   'of the replay, the message, author and author date of ORIGINAL. '
                                   'Exit 0 K built (K on stdout), 1 error, 2 refused, 3 conflict left, '
                                   '6 K failed its own checks, 13 a name defined twice.')
    m.add_argument('--main', required=True, metavar='SHA', help="the commit to replay onto (M): main's tip, or another PR's candidate")
    m.add_argument('--head', required=True, metavar='SHA', help='the head commit of the PR branch (H)')
    m.add_argument('--original', required=True, metavar='SHA',
                   help="the builder's commit C, one parent, in the history of HEAD")
    m.add_argument('--repo', default='.', help='the project checkout that holds the three commits (default .)')
    m.add_argument('--config', metavar='FILE',
                   help='settings file; default: .github/merge-tool.json as it is in MAIN (never the PR head)')
    m.add_argument('--json', metavar='PATH', help="write the audit record there; '-' = stdout instead of K")
    m.add_argument('--work', metavar='DIR', help='keep the scratch clone and logs in DIR (must be empty); '
                                                 'default: a temporary folder, removed at the end')
    m.add_argument('--ref', metavar='REF', help='also store K in the project checkout under this ref '
                                                '(e.g. refs/heads/agent/candidate/pr-7-abc1234)')
    m.add_argument('--mergiraf', default=os.environ.get('MERGE_TOOL_MERGIRAF'), help='path of mergiraf')
    m.add_argument('--weave', default=os.environ.get('MERGE_TOOL_WEAVE'), help='path of weave-driver')
    for name, what in NOT_BUILT.items():
        s = sub.add_parser(name, help=f'{what} (not built)')
        s.add_argument('rest', nargs=argparse.REMAINDER)
    return p


def main(argv, core, project=None):
    a = parser().parse_args(argv)
    if a.cmd == 'merge':
        return core.ci_merge(a)
    print(f'merge.py ci {a.cmd}: not built', file=sys.stderr)
    return 1
