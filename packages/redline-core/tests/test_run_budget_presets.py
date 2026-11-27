"""The run budget settings are named in the presets that cap recording for production-like use."""

from __future__ import annotations

from redline_core.conf import PRESETS, Settings


def test_presets_name_the_run_budget_explicitly():
    defaults = Settings()
    for name in ("shared-dev", "production"):
        preset = PRESETS[name]
        assert preset["run_sample_rate"] == defaults.run_sample_rate == 1.0
        assert preset["run_sample_max_per_s"] == defaults.run_sample_max_per_s == 50
        # the preset is still a valid configuration
        assert Settings(preset=name).run_sample_max_per_s == 50
