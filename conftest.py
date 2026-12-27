import pytest

import pacing


@pytest.fixture(autouse=True)
def fresh_limits():
    for gate in (pacing.bili, pacing.dy, pacing.yt):
        gate.reset()
    yield
    for gate in (pacing.bili, pacing.dy, pacing.yt):
        gate.reset()
