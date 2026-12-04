import os
open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'RAN-ast.txt'), 'w').write('imported')
raise SystemExit('the ast.py of the repo was imported')
