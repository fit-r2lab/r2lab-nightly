from decisions import is_mass_failure


def test_night_of_2026_12_09():
    # 32 nodes, fit35 never reached the frisbee stage, the load timed out,
    # and 32 nodes were then reported as unreachable
    assert is_mass_failure(32, 32)
    assert is_mass_failure(31, 32)


def test_isolated_failures_are_blamed_on_nodes():
    assert not is_mass_failure(0, 32)
    assert not is_mass_failure(1, 32)
    assert not is_mass_failure(5, 32)
    assert not is_mass_failure(15, 32)


def test_threshold():
    assert is_mass_failure(16, 32)


def test_tiny_scope_never_triggers():
    assert not is_mass_failure(3, 3)
    assert not is_mass_failure(5, 5)
