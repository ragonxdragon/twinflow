"""The link budget's arithmetic, one term at a time.

Each test names the rule it holds: IC-IOT-02 for the exponent model against
free space, VG-IOT-15 for the two limiting cases of polarization loss,
INV-RF-3, INV-RF-6, and INV-RF-7 from docs/design/iot-fleet.md 7.4. The fading
probability is checked two ways that share nothing with the sum in the module:
the Rayleigh closed form, and a seeded simulation of the channel itself.
"""

from __future__ import annotations

import math

import pytest

from twinflow.rng import generator_for
from twinflow.sensors import (
    MAX_K_FACTOR_DB,
    MODELING_ASSUMPTION,
    OCCLUSION_LOSS_DB,
    RF_CONSTANTS,
    SPEED_OF_LIGHT,
    Band,
    LinkTerms,
    Material,
    PhysicalConstant,
    RfError,
    center_frequency_hz,
    circular_to_linear_loss_db,
    dipole_pattern_db,
    free_space_path_loss_db,
    linear_polarization_loss_db,
    occlusion_loss_db,
    patch_pattern_db,
    path_loss_db,
    rician_survival,
    wavelength_m,
)

CARRIER_HZ = 915.0e6


# ------------------------------------------------------------------ constants


def test_inv_rf_6_every_constant_names_a_source():
    assert len(RF_CONSTANTS) >= 15
    assert len({constant.name for constant in RF_CONSTANTS}) == len(RF_CONSTANTS)
    for constant in RF_CONSTANTS:
        assert constant.source.strip(), constant.name
        # An assumption says so in one fixed sentence. Anything else names a
        # publication, and a publication has a year or a release in its name.
        assert constant.assumed or any(character.isdigit() for character in constant.source)


def test_inv_rf_6_a_constant_with_no_source_is_refused():
    with pytest.raises(RfError, match="names no source"):
        PhysicalConstant(name="mystery", value=1.0, unit="dB", source="  ")


def test_an_assumption_is_told_apart_from_a_published_number():
    assert not SPEED_OF_LIGHT.assumed
    assert all(constant.source == MODELING_ASSUMPTION for constant in OCCLUSION_LOSS_DB.values())


def test_inv_rf_7_occlusion_is_ordered_by_material():
    per_layer = [OCCLUSION_LOSS_DB[material].value for material in Material]
    assert list(Material) == [
        Material.NONE,
        Material.CARDBOARD,
        Material.LIQUID,
        Material.METAL,
    ]
    assert per_layer == sorted(per_layer)
    assert len(set(per_layer)) == len(per_layer)
    assert per_layer[0] == 0.0


def test_occlusion_grows_with_every_layer_of_anything_but_air():
    for material in (Material.CARDBOARD, Material.LIQUID, Material.METAL):
        losses = [occlusion_loss_db(material, layers) for layers in range(6)]
        assert losses[0] == 0.0
        assert all(
            deeper > shallower for shallower, deeper in zip(losses, losses[1:], strict=False)
        )
    assert occlusion_loss_db(Material.NONE, 5) == 0.0
    with pytest.raises(RfError):
        occlusion_loss_db(Material.METAL, -1)


# ------------------------------------------------------------------ path loss


def test_the_band_centers_sit_inside_their_bands():
    assert center_frequency_hz(Band.US_902_928) == 915.0e6
    assert center_frequency_hz(Band.EU_865_868) == 866.5e6
    assert center_frequency_hz(Band.EU_915_921) == 918.0e6
    assert wavelength_m(CARRIER_HZ) == pytest.approx(0.327642, abs=1e-6)


@pytest.mark.parametrize("distance", [0.1, 0.5, 1.0, 2.5, 7.0, 30.0])
def test_ic_iot_02_exponent_two_is_free_space(distance):
    modeled = path_loss_db(distance, CARRIER_HZ, exponent=2.0)
    closed_form = free_space_path_loss_db(distance, CARRIER_HZ)
    assert abs(modeled - closed_form) <= 1e-12 * abs(closed_form)


def test_free_space_loss_is_six_decibels_a_doubling():
    near = free_space_path_loss_db(2.0, CARRIER_HZ)
    far = free_space_path_loss_db(4.0, CARRIER_HZ)
    assert far - near == pytest.approx(20 * math.log10(2), abs=1e-12)


@pytest.mark.parametrize("exponent", [0.5, 2.0, 2.5, 3.5])
def test_inv_rf_3_received_power_falls_with_distance(exponent):
    distances = [0.2 * step for step in range(1, 100)]
    losses = [path_loss_db(distance, CARRIER_HZ, exponent=exponent) for distance in distances]
    assert all(farther > nearer for nearer, farther in zip(losses, losses[1:], strict=False))


def test_a_steeper_exponent_loses_more_past_the_reference_and_less_before_it():
    assert path_loss_db(5.0, CARRIER_HZ, exponent=3.0) > path_loss_db(5.0, CARRIER_HZ)
    assert path_loss_db(0.5, CARRIER_HZ, exponent=3.0) < path_loss_db(0.5, CARRIER_HZ)
    assert path_loss_db(1.0, CARRIER_HZ, exponent=3.0) == path_loss_db(1.0, CARRIER_HZ)


@pytest.mark.parametrize(
    "call",
    [
        lambda: path_loss_db(0.0, CARRIER_HZ),
        lambda: path_loss_db(-1.0, CARRIER_HZ),
        lambda: path_loss_db(1.0, CARRIER_HZ, exponent=0.0),
        lambda: free_space_path_loss_db(0.0, CARRIER_HZ),
        lambda: wavelength_m(0.0),
        lambda: patch_pattern_db(0.1, exponent=0.0),
    ],
)
def test_a_quantity_physics_does_not_allow_is_refused(call):
    with pytest.raises(RfError):
        call()


# ----------------------------------------------------- patterns, polarization


def test_vg_iot_15_the_two_limiting_cases_of_polarization_loss():
    assert circular_to_linear_loss_db() == pytest.approx(3.0, abs=0.1)
    assert linear_polarization_loss_db(0.0) == pytest.approx(0.0, abs=0.1)


def test_crossed_linear_polarizations_stop_at_the_floor():
    crossed = linear_polarization_loss_db(math.pi / 2)
    assert crossed == 30.0
    assert linear_polarization_loss_db(math.radians(45)) == pytest.approx(3.0103, abs=1e-4)
    angles = [math.radians(degrees) for degrees in range(91)]
    losses = [linear_polarization_loss_db(angle) for angle in angles]
    assert all(later >= earlier for earlier, later in zip(losses, losses[1:], strict=False))


def test_a_dipole_peaks_broadside_and_nulls_along_its_axis():
    assert dipole_pattern_db(math.pi / 2) == pytest.approx(0.0, abs=1e-12)
    assert dipole_pattern_db(0.0) == -30.0
    assert dipole_pattern_db(math.radians(30)) == pytest.approx(10 * math.log10(0.25), abs=1e-9)


def test_a_patch_peaks_on_boresight_and_is_dark_behind():
    assert patch_pattern_db(0.0, exponent=2.0) == 0.0
    assert patch_pattern_db(math.radians(60), exponent=2.0) == pytest.approx(
        10 * math.log10(0.25), abs=1e-9
    )
    assert patch_pattern_db(math.radians(120), exponent=2.0) == -30.0
    # A higher exponent is a narrower beam.
    assert patch_pattern_db(math.radians(40), exponent=6.0) < patch_pattern_db(
        math.radians(40), exponent=2.0
    )


# --------------------------------------------------------------------- fading


@pytest.mark.parametrize("fade_db", [-20.0, -6.0, -1.0, 0.0, 2.0, 5.0, 9.0])
def test_far_below_zero_decibels_of_k_the_fading_is_rayleigh(fade_db):
    """With no line of sight the power gain is exponential: P(gain >= x) = exp(-x)."""
    expected = math.exp(-(10 ** (fade_db / 10)))
    assert rician_survival(-200.0, fade_db) == pytest.approx(expected, rel=1e-12)


@pytest.mark.parametrize("k_factor_db", [-10.0, 0.0, 6.0, 12.0, 20.0])
def test_the_fading_sum_agrees_with_a_simulated_channel(k_factor_db):
    """The channel is a fixed line-of-sight part plus a complex Gaussian scattered part."""
    samples = 200_000
    k = 10 ** (k_factor_db / 10)
    rng = generator_for("test.rf.rician.channel", base_seed=20260813)
    scattered = math.sqrt(1 / (2 * (k + 1)))
    in_phase = math.sqrt(k / (k + 1)) + scattered * rng.standard_normal(samples)
    quadrature = scattered * rng.standard_normal(samples)
    gain = in_phase**2 + quadrature**2
    assert float(gain.mean()) == pytest.approx(1.0, abs=0.01)

    for fade_db in (-10.0, -3.0, 0.0, 1.5, 3.0):
        observed = float((gain >= 10 ** (fade_db / 10)).mean())
        expected = rician_survival(k_factor_db, fade_db)
        sigma = math.sqrt(max(expected * (1 - expected), 1e-12) / samples)
        assert abs(observed - expected) <= 4 * sigma + 1e-9, (k_factor_db, fade_db)


@pytest.mark.parametrize("k_factor_db", [-200.0, -3.0, 6.0, 20.0])
def test_a_deeper_required_gain_is_never_more_likely(k_factor_db):
    fades = [-40.0 + 0.25 * step for step in range(260)]
    survival = [rician_survival(k_factor_db, fade) for fade in fades]
    assert all(0.0 <= value <= 1.0 for value in survival)
    assert all(
        later <= earlier + 1e-12 for earlier, later in zip(survival, survival[1:], strict=False)
    )
    assert survival[0] > 0.999
    assert survival[-1] < 1e-6
    assert rician_survival(k_factor_db, 500.0) == 0.0


def test_a_stronger_line_of_sight_fades_less_often():
    """Three decibels below the mean is common with no line of sight and rare with a strong one."""
    below_mean = [rician_survival(k, -3.0) for k in (-200.0, 0.0, 6.0, 12.0, 20.0)]
    assert all(later > earlier for earlier, later in zip(below_mean, below_mean[1:], strict=False))
    assert below_mean[-1] > 0.999


def test_a_k_factor_past_the_sum_is_refused():
    with pytest.raises(RfError, match="outside the fading sum"):
        rician_survival(MAX_K_FACTOR_DB + 0.1, 0.0)


# --------------------------------------------------------------------- budget


def _terms(**changes: float) -> LinkTerms:
    base = {
        "tx_power_dbm": 30.0,
        "cable_loss_db": 1.0,
        "reader_gain_dbi": 6.0,
        "tag_gain_dbi": 2.0,
        "path_loss_db": 41.0,
        "polarization_loss_db": 3.0,
        "occlusion_loss_db": 0.0,
        "backscatter_loss_db": 8.0,
        "tag_sensitivity_dbm": -20.0,
        "reader_sensitivity_dbm": -80.0,
    }
    return LinkTerms(**{**base, **changes})


def test_the_budget_adds_up_term_for_term():
    terms = _terms()
    assert terms.tag_power_dbm == pytest.approx(30 - 1 + 6 + 2 - 41 - 3)
    assert terms.reader_power_dbm == pytest.approx(terms.tag_power_dbm - 8 + 2 + 6 - 1 - 41)
    assert terms.forward_margin_db == pytest.approx(13.0)
    assert terms.reverse_margin_db == pytest.approx(31.0)
    assert terms.closes


def test_the_fade_threshold_is_set_by_whichever_link_is_shorter():
    forward_limited = _terms(path_loss_db=58.0)
    assert forward_limited.forward_margin_db == pytest.approx(-4.0)
    assert forward_limited.fade_threshold_db == pytest.approx(4.0)
    assert not forward_limited.closes

    # The return trip crosses the channel twice, so it needs half the gain per decibel short.
    reverse_limited = _terms(reader_sensitivity_dbm=-43.0)
    assert reverse_limited.forward_margin_db > 0
    assert reverse_limited.reverse_margin_db == pytest.approx(-6.0)
    assert reverse_limited.fade_threshold_db == pytest.approx(3.0)


def test_a_round_closes_as_often_as_fading_clears_the_threshold():
    terms = _terms(path_loss_db=58.0)
    assert terms.round_probability(6.0) == rician_survival(6.0, 4.0)
    assert _terms().round_probability(6.0) > 0.99
