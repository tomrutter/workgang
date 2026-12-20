"""T91: the soak mode itself (tests/e2e/soak.py): a seed always plans the same kills, and two seeded runs pass."""
import sys

import pytest
import soak

pytestmark = pytest.mark.e2e


def test_a_seed_replays_the_same_kills():
    assert soak.plan(1234, 3) == soak.plan(1234, 3)
    assert len({str(soak.plan(s, 3)) for s in range(20)}) > 10


@pytest.mark.parametrize("seed", [1000, 1003])   # on POSIX: a held git call then a fault point; two fault points
def test_seeded_soak_run(tmp_path, seed):
    log = soak.one(seed, 3, tmp_path)
    if sys.platform != "win32":   # Windows draws no git-call kills, so its plans differ
        assert sum(x.startswith("killed at") for x in log) >= 1, log
