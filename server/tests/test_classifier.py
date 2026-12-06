"""Unit tests for subsidence hazard classification logic.

Owns validating pure threshold evaluation and DGMS compliance rules.
Must NOT require database access or issue network requests.
"""
import pytest
from app.services.hazard_classifier import (
    classify_hazard,
    get_hazard_details,
)


@pytest.mark.parametrize(
    "tilt_x,tilt_y,vib_rms,expected_level",
    [
        (0.4, 0.4, 0.01, 0),
        (0.5, 0.0, 0.0, 1),
        (0.7, 0.7, 0.01, 1),
        (1.0, 0.0, 0.0, 2),
        (1.5, 1.5, 0.01, 2),
        (2.0, 0.0, 0.0, 3),
        (-2.5, 0.0, 0.0, 3),
        (0.0, 0.0, 0.049, 0),
        (0.0, 0.0, 0.05, 1),
        (0.0, 0.0, 0.15, 2),
        (0.0, 0.0, 0.30, 3),
        (0.6, 0.0, 0.20, 2),
    ],
)
def test_hazard_classifier_spec_matrix(tilt_x, tilt_y, vib_rms, expected_level):
    """Verifies all exact specification threshold matrix cases."""
    level = classify_hazard(tilt_x, tilt_y, vib_rms)
    assert level == expected_level, (
        f"classify_hazard({tilt_x}, {tilt_y}, {vib_rms}) returned {level}, expected {expected_level}"
    )


def test_shock_flag_does_not_change_level():
    """Verifies that an isolated SW160 shock flag is recorded but does NOT elevate danger level."""
    # (0.1, 0.1, 0.01 with shock=True, no prior shock, below corroboration) -> level 0
    level = classify_hazard(0.1, 0.1, 0.01, shock=True, prior_consecutive_shocks=0)
    assert level == 0

    details = get_hazard_details(0.1, 0.1, 0.01, shock=True)
    assert details["level"] == 0
    assert details["status"] == "normal"
    assert any("shock" in r.lower() for r in details["reasons"])


def test_shock_consecutive_elevates_to_watch():
    """Verifies that consecutive SW160 shocks (2+ in a row) elevate normal readings to Watch (1)."""
    level = classify_hazard(0.1, 0.1, 0.01, shock=True, prior_consecutive_shocks=1)
    assert level == 1

    details = get_hazard_details(0.1, 0.1, 0.01, shock=True, prior_consecutive_shocks=1)
    assert details["level"] == 1
    assert details["status"] == "watch"
    assert details["score"] >= 0.2
    assert any("consecutive" in r.lower() for r in details["reasons"])


@pytest.mark.parametrize(
    "tilt_x,tilt_y,vib_rms",
    [
        (0.30, 0.0, 0.01),
        (0.0, -0.35, 0.01),
        (0.1, 0.1, 0.03),
    ],
)
def test_shock_corroborated_by_borderline_mpu_elevates_to_watch(tilt_x, tilt_y, vib_rms):
    """Verifies that shock=True with borderline MPU-6050 tilt (>=0.3°) or vib (>=0.03g) elevates to Watch (1)."""
    assert classify_hazard(tilt_x, tilt_y, vib_rms, shock=False) == 0
    assert classify_hazard(tilt_x, tilt_y, vib_rms, shock=True) == 1

    details = get_hazard_details(tilt_x, tilt_y, vib_rms, shock=True)
    assert details["level"] == 1
    assert details["status"] == "watch"
    assert any("borderline" in r.lower() for r in details["reasons"])


def test_shock_never_downgrades_higher_level():
    """Verifies that shock Watch elevation never lowers Warning (2) or Critical (3) levels."""
    assert classify_hazard(1.2, 0.0, 0.01, shock=True, prior_consecutive_shocks=2) == 2
    assert classify_hazard(0.0, 0.0, 0.35, shock=True, prior_consecutive_shocks=2) == 3
