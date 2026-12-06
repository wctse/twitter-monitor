from main import _credit_alerts


def test_low_balance_alerts_once_then_recovers():
    state = {}
    first = _credit_alerts(state, False, 150_000, 200_000)
    assert len(first) == 1 and "credits low" in first[0] and "$1.50" in first[0]
    assert _credit_alerts(state, False, 100_000, 200_000) == []
    recovered = _credit_alerts(state, False, 1_000_000, 200_000)
    assert len(recovered) == 1 and "topped up" in recovered[0]
    assert _credit_alerts(state, False, 1_000_000, 200_000) == []


def test_out_of_credits_alerts_once_then_recovers():
    state = {}
    first = _credit_alerts(state, True, None, 200_000)
    assert len(first) == 1 and "OUT OF CREDITS" in first[0]
    assert _credit_alerts(state, True, 0, 200_000) == []
    restored = _credit_alerts(state, False, None, 200_000)
    assert len(restored) == 1 and "restored" in restored[0]


def test_healthy_balance_sends_nothing():
    assert _credit_alerts({}, False, 5_000_000, 200_000) == []
    assert _credit_alerts({}, False, None, 200_000) == []
