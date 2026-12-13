"""LIVE05 is prepared on paper only: no approval, no database, no run path."""

import pytest

from src.solana.live import calibration, run
from src.solana.providerbudget.ledger import RETIRED_APPROVALS

LIVE05 = "RH_SOLANA_LIVE_OBSERVATION_05"


def test_no_discovery_approval_is_enabled():
    assert dict(run.DISCOVERY_APPROVALS) == {}
    assert LIVE05 not in run.DISCOVERY_APPROVALS


def test_the_earlier_runs_stay_refused():
    for index in range(1, 5):
        assert f"RH_SOLANA_LIVE_OBSERVATION_0{index}" in RETIRED_APPROVALS


def test_the_calibration_approval_cannot_stand_in_for_a_live_run():
    with pytest.raises(calibration.CalibrationRefused):
        calibration.approval_id_for(LIVE05, simulated=False)
    assert not calibration.APPROVAL_PATTERN.fullmatch(LIVE05)
    assert calibration.SCOPE == "COST_CALIBRATION"
    assert set(calibration.METHODS) == {"getTransaction", "getSignaturesForAddress"}
