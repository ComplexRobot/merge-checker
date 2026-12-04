import os
open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'RAN-yaml.txt'), 'w').write('imported')
raise SystemExit('the yaml.py of the repo was imported')
