"""
Pure decision logic for the nightly, kept free of any rhubarbe / asyncio
dependency so that it can be unit-tested anywhere.
"""

# when this fraction of the nodes fail the very same stage, the cause is much
# more likely to be the procedure itself (global timeout, network, frisbeed...)
# than that many nodes breaking at once - so we do not blame the nodes
MASS_FAILURE_RATIO = 0.5
# with just a handful of nodes in scope (manual runs), the ratio means nothing
MASS_FAILURE_MIN_NODES = 6


def is_mass_failure(n_failed, n_total):
    """
    True if so many nodes failed one stage that we should suspect
    the procedure and not the nodes
    """
    if n_total < MASS_FAILURE_MIN_NODES:
        return False
    return n_failed / n_total >= MASS_FAILURE_RATIO
