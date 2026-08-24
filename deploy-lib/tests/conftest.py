import sys
from pathlib import Path

# Make deploylib importable when tests are run from the repo root:
#   python3 -m pytest deploy-lib/tests
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
