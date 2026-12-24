import json
from pathlib import Path

import pytest

from quant_paper_sim.readers.signals import load_signals


@pytest.mark.parametrize("day", ["2026-07-29", "2026-06-01"])
def test_regime_age_and_future(day, tmp_path):
    cfg = {
        "signals": {"path": str(Path(__file__).parent / "fixtures/signals.yaml")},
        "regime": {"path": str(tmp_path / "r.json")},
    }
    (tmp_path / "r.json").write_text(json.dumps({"as_of": day, "position_scale": 0.5}))
    with pytest.raises(ValueError, match="future|stale"):
        load_signals(cfg, tmp_path / "cfg.yaml")
