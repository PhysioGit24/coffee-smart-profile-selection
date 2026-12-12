"""Run the whole test suite (offline + integration) with plain Python — no pytest
needed. Usage: .venv/bin/python tests/run_all.py
"""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import test_diagnose
import test_engine
import test_integration
import test_offline
import test_poller
import test_roast

if __name__ == "__main__":
    print("── engine ──────────────────────────────")
    ok0 = test_engine._run()
    print("\n── diagnose (Phase 2) ──────────────────")
    okd = test_diagnose._run()
    print("\n── roast colorimetry ───────────────────")
    okr = test_roast._run()
    print("\n── shot detection ──────────────────────")
    okp = test_poller._run()
    print("\n── offline ─────────────────────────────")
    ok1 = test_offline._run()
    print("\n── integration (vs mock machine) ───────")
    ok2 = test_integration._run()
    everything = ok0 and okd and okr and okp and ok1 and ok2
    print("\n" + ("ALL TESTS PASSED ✓" if everything else "SOME TESTS FAILED ✗"))
    sys.exit(0 if everything else 1)
