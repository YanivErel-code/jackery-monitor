"""Same-day calibration must not learn from future, curtailed or stale hours."""
from copy import deepcopy

import pytest

from solar_calibration import fit_intraday_solar_scale

DAY = 1_790_000_000 // 86400 * 86400


def fixture(ratio=1.2):
    history, weather = [], []
    for hour in (8, 9):
        ts = DAY + hour * 3600
        history.append({'ts': ts, 'history_complete': True, 'solar_wh': 2000 * ratio,
                        'system_soc': 45, 'battery_pct': 50, 'ac_input_w': 0,
                        'soc_source_known_buckets': 60, 'soc_source_ts_min': ts + 30,
                        'soc_source_ts_max': ts + 3570})
        weather.append({'ts': ts + 3600, 'ghi_w_m2': 500, 'cloud_cover_pct': 90})
    return history, weather


def fitted(history, weather, now=DAY + 11 * 3600):
    return fit_intraday_solar_scale(history, weather, 4, {}, now_ts=now)


def test_consistent_measured_energy_only_applies_half_the_bias():
    history, weather = fixture()
    result = fitted(history, weather)
    assert result['scale'] == pytest.approx(1.1)
    assert result['eligible_hours'] == 2
    assert result['source'] == 'intraday_observations'
    # GHI already reflects clouds; cloud percentage must not attenuate it again.
    for w in weather:
        w['cloud_cover_pct'] = 0
    assert fitted(history, weather)['scale'] == result['scale']


@pytest.mark.parametrize(('field', 'value'), [
    ('history_complete', False), ('soc_fit_excluded', True), ('ac_input_w', 200),
    ('system_soc', 85), ('battery_pct', 90), ('soc_source_known_buckets', 20),
    ('soc_source_known_buckets', 59),
    ('soc_source_ts_min', DAY), ('solar_wh', float('nan')), ('ac_input_w', None),
])
def test_one_usable_hour_is_insufficient(field, value):
    history, weather = fixture()
    history[1][field] = value
    assert fitted(history, weather)['scale'] == 1


def test_future_and_other_day_evidence_cannot_change_current_projection():
    history, weather = fixture()
    history[1]['ts'] += 86400
    assert fitted(history, weather)['scale'] == 1
    history, weather = fixture()
    assert fitted(history, weather, now=DAY + 9 * 3600 + 1800)['scale'] == 1


def test_correction_expires_and_inconsistent_weather_does_not_create_a_trend():
    history, weather = fixture()
    assert fitted(history, weather, now=DAY + 13 * 3600)['reason'] == 'stale_observations'
    history[1]['solar_wh'] = 1200
    assert fitted(history, weather)['scale'] == 1


@pytest.mark.parametrize(('ratio', 'expected'), [(1.8, 1.2), (0.5, 0.6), (1, 1)])
def test_correction_is_bounded_and_does_not_adjust_an_unbiased_model(ratio, expected):
    # Repeated severe shortfalls now follow site yield plus a 0.1 allowance.
    history, weather = fixture(ratio)
    assert fitted(history, weather)['scale'] == expected


def test_duplicate_hour_cannot_supply_independent_evidence():
    history, weather = fixture()
    history.append(deepcopy(history[0]))
    assert fitted(history, weather)['reason'] == 'duplicate_history'


def test_repeated_severe_site_shortfall_is_not_discarded_as_an_outlier():
    history, weather = fixture(0.3)
    result = fitted(history, weather)
    assert result['scale'] == pytest.approx(0.4)
    assert result['reason'] == 'severe_site_shortfall'
    assert result['observed_ratio'] == pytest.approx(0.3)


def test_recent_recovery_replaces_an_older_same_day_solar_shortfall():
    history, weather = fixture(0.5)
    for hour in (10, 11):
        row = deepcopy(history[-1])
        ts = DAY + hour * 3600
        row.update(ts=ts, solar_wh=2000, soc_source_ts_min=ts + 30,
                   soc_source_ts_max=ts + 3570)
        history.append(row)
        weather.append({'ts': ts + 3600, 'ghi_w_m2': 500})
    assert fitted(history, weather, now=DAY + 12 * 3600)['scale'] == 1


# ---------- a day running far sunnier than the forecast ----------
from solar_calibration import fit_intraday_solar_surplus, surplus_solar_w  # noqa: E402


def sunny_day_fixture(today_wh=1800, predicted_ghi=75, best_wh=2000):
    """Yesterday every hour made `best_wh`; today the weather says overcast
    (coefficient 4 x 75 = 300 W) while the panels make `today_wh`."""
    history, weather = [], []
    for hour in (9, 10, 11, 12, 13):
        history.append({'ts': DAY - 86400 + hour * 3600, 'history_complete': True, 'solar_wh': best_wh})
    for hour in (9, 10):
        ts = DAY + hour * 3600
        history.append({'ts': ts, 'history_complete': True, 'solar_wh': today_wh,
                        'system_soc': 85, 'battery_pct': 90, 'ac_input_w': 400})
        weather.append({'ts': ts + 3600, 'ghi_w_m2': predicted_ghi})
    return history, weather


def surplus(history, weather, now=DAY + 11 * 3600 + 120):
    return fit_intraday_solar_surplus(history, weather, 4, {}, now_ts=now)


def test_two_hours_far_over_the_estimate_report_how_clear_the_day_is():
    result = surplus(*sunny_day_fixture())
    assert result['clearness'] == pytest.approx(0.9)
    assert result['hour_best_w'][12] == 2000
    # The ordinary correction throws these hours out (over double, low light).
    history, weather = sunny_day_fixture()
    assert fitted(history, weather, now=DAY + 11 * 3600 + 120)['scale'] == 1.0


def test_the_lower_of_the_two_hours_sets_the_clearness():
    history, weather = sunny_day_fixture()
    history[-1]['solar_wh'] = 1000
    assert surplus(history, weather)['clearness'] == pytest.approx(0.5)


@pytest.mark.parametrize('change', [
    lambda h, w: h[-1].update(solar_wh=400),             # only 1.33x the estimate
    lambda h, w: h[-2].update(solar_wh=400),
    lambda h, w: h[-1].update(history_complete=False),
    lambda h, w: w[-1].update(ghi_w_m2=20),              # estimate too small to compare
    lambda h, w: [r.update(solar_wh=200) for r in h[:5]],  # no clear-day mark
    lambda h, w: h.pop(),                                # last hour missing
])
def test_anything_short_of_two_clear_hours_changes_nothing(change):
    history, weather = sunny_day_fixture()
    change(history, weather)
    assert surplus(history, weather) is None


def test_old_sunshine_is_not_evidence_two_hours_later():
    assert surplus(*sunny_day_fixture(), now=DAY + 13 * 3600 + 120) is None


def test_estimate_is_pulled_up_part_way_and_less_each_hour_and_never_down():
    found = {'clearness': 0.9, 'hour_best_w': {12: 2000.0, 13: 2000.0, 15: 400.0}}
    assert surplus_solar_w(300, found, 12, 0) == pytest.approx(300 + 0.8 * 1500)
    assert surplus_solar_w(300, found, 13, 1) == pytest.approx(300 + 0.64 * 1500)
    assert surplus_solar_w(900, found, 15, 3) == 900      # already above today's mark
    assert surplus_solar_w(300, found, 17, 5) == 300      # no mark for the hour
