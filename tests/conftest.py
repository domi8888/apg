import tempfile
from pathlib import Path

import pytest


@pytest.fixture
def workdir() -> Path:
    return Path(tempfile.mkdtemp(prefix="apg-test-"))
