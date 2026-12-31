"""Oracle traversal shared by Harbor task generation and grading."""


def iter_oracles(oracle):
    """Yield the root and all nested graders, including those inside a CompoundedOracle."""
    yield oracle
    for child in (getattr(oracle, "oracles", None) or {}).values():
        yield from iter_oracles(child)
