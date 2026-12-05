from types import SimpleNamespace

import pytest

from sregym.service.apps.composite_app import CompositeApp


class PlatformError(RuntimeError):
    pass


def make_app(name, error=None):
    calls = []

    def step():
        calls.append(name)
        if error is not None:
            raise error

    return SimpleNamespace(name=name, namespace=name, deploy=step, start_workload=step, cleanup=step, calls=calls)


@pytest.mark.parametrize("method", ["deploy", "start_workload", "cleanup"])
def test_failure_in_one_app_is_raised_after_every_app_ran(method):
    healthy = make_app("healthy")
    broken = make_app("broken", PlatformError("image has no arm64 variant"))
    composite = CompositeApp([healthy, broken])

    with pytest.raises(PlatformError, match="image has no arm64 variant"):
        getattr(composite, method)()

    assert healthy.calls == ["healthy"]
    assert broken.calls == ["broken"]


def test_every_failure_is_reported_on_the_raised_error():
    composite = CompositeApp(
        [make_app("first", ValueError("first broke")), make_app("second", KeyError("second broke"))]
    )

    with pytest.raises(ValueError, match="first broke") as raised:
        composite.deploy()

    notes = raised.value.__notes__
    assert "deploy() failed for 2 of 2 apps" in notes[0]
    assert "second: KeyError" in notes[1]


def test_success_returns_quietly():
    apps = [make_app("a"), make_app("b")]

    CompositeApp(apps).deploy()

    assert [app.calls for app in apps] == [["a"], ["b"]]
