"""Each pytest process (an xdist worker included) has its own bot SQLite directory."""
import os
from pathlib import Path


def test_bot_data_dir_belongs_to_this_xdist_worker() -> None:
    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    assert Path(os.environ["DIPLOMACY_BOT_DATA_DIR"]).name.startswith(f"diplomacy-bot-test-{worker}-")
