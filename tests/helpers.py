"""Point the app at a throwaway data dir before anything is imported. Always: a DATA_DIR already exported may be a real one."""
import os
import sys
import tempfile

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="pawed-test-")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
