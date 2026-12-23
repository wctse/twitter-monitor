from main import _balance_alerts


def test_low_balance_alerts_once_then_recovers():
    state = {}
    first = _balance_alerts(state, False, 1.5, 2)
    assert len(first) == 1 and "balance low" in first[0] and "$1.50" in first[0]
    assert _balance_alerts(state, False, 1.0, 2) == []
    recovered = _balance_alerts(state, False, 10.0, 2)
    assert len(recovered) == 1 and "topped up" in recovered[0]
    assert _balance_alerts(state, False, 10.0, 2) == []


def test_out_of_balance_alerts_once_then_recovers():
    state = {}
    first = _balance_alerts(state, True, None, 2)
    assert len(first) == 1 and "OUT OF BALANCE" in first[0]
    assert _balance_alerts(state, True, 0.0, 2) == []
    restored = _balance_alerts(state, False, None, 2)
    assert len(restored) == 1 and "restored" in restored[0]


def test_healthy_balance_sends_nothing():
    assert _balance_alerts({}, False, 50.0, 2) == []
    assert _balance_alerts({}, False, None, 2) == []
