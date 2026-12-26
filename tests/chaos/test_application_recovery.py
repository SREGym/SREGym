import contextlib
import hashlib
import json
import subprocess
from collections import Counter
from types import SimpleNamespace

import pytest

from sregym.conductor.oracles import application_recovery
from sregym.conductor.oracles.application_recovery import ApplicationRecoveryCheck
from sregym.conductor.oracles.apps.hotel_reservation.slo_recovery import HotelReservationRecoveryCheck
from sregym.conductor.oracles.apps.social_network.slo_recovery import SocialNetworkRecoveryCheck


class ExampleCheck(ApplicationRecoveryCheck):
    collections = {"records": ("database", "app", "records")}

    def verify_requests(self, url, records):
        if not self.works:
            raise ValueError("Incorrect response")


def shell_output(rows):
    """What the fingerprint script prints: each record's hash with sorted keys, then the count."""
    hashes = [
        hashlib.md5(json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
        for row in rows
    ]
    return "\n".join(hashes) + f"\n{len(hashes)}\n"


@pytest.fixture
def check(monkeypatch):
    check = ExampleCheck(SimpleNamespace(namespace="app", frontend_service="frontend", frontend_port=80))
    check.works = True
    check.rows = [{"id": 1, "value": "original"}]
    monkeypatch.setattr(check, "_kubectl", lambda *args: shell_output(check.rows))
    monkeypatch.setattr(check, "frontend", lambda: contextlib.nullcontext("http://localhost"))
    monkeypatch.setattr("sregym.conductor.oracles.application_recovery.time.sleep", lambda _: None)
    check.capture_baseline()
    return check


def test_new_data_and_equivalent_replacements_are_allowed(check):
    check.rows = [{"value": "original", "id": 1}, {"id": 2, "value": "new"}]
    assert check.evaluate().success


@pytest.mark.parametrize("rows", [[], [{"id": 1, "value": "changed"}], [{"id": 2, "value": "original"}]])
def test_lost_or_changed_baseline_records_fail(check, rows):
    check.rows = rows
    result = check.evaluate()
    assert not result.success
    assert result.reason == "application_data_changed"


def test_record_counts_alone_cannot_hide_data_loss(check):
    check.rows = [{"id": 2, "value": "new"}] * 10
    assert not check.evaluate().success


def test_records_are_hashed_in_the_database_shell(check, monkeypatch):
    calls = []
    monkeypatch.setattr(check, "_kubectl", lambda *args: calls.append(args) or shell_output(check.rows))
    assert check.read_fingerprints("records") == check.baseline["records"]
    (call,) = calls
    assert call[:7] == ("exec", "service/database", "--", "mongo", "--quiet", "app", "--eval")
    assert call[7].startswith('var COLLECTION = "records";')
    assert "hex_md5" in call[7]


@pytest.mark.parametrize(
    "output",
    [
        "",
        "a" * 32 + "\n",  # count line lost
        "a" * 32 + "\n" + "b" * 32 + "\n3\n",
        "a" * 32 + "\n" + "b" * 20 + "\n",  # cut inside a hash
        "a" * 32 + "\n1",  # cut inside a hash that starts with the count's digits
        "not a hash\n1\n",
    ],
)
def test_incomplete_fingerprint_output_is_rejected(check, monkeypatch, output):
    calls = []
    monkeypatch.setattr(check, "_kubectl", lambda *args: calls.append(args) or output)
    with pytest.raises(ValueError, match="Invalid application records in records"):
        check.read_fingerprints("records")
    assert len(calls) == 3


@pytest.mark.parametrize(
    "first",
    [
        application_recovery.KubectlError(1, ["kubectl", "exec"], b"", b"error: stream closed"),
        subprocess.TimeoutExpired(["kubectl", "exec"], 60),
        "a" * 32 + "\n",  # count line lost
    ],
)
def test_failed_or_cut_off_read_is_retried(check, monkeypatch, first):
    attempts = iter([first, shell_output(check.rows), first, '[{"id": 1}]'])

    def kubectl(*args):
        result = next(attempts)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(check, "_kubectl", kubectl)
    assert check.read_fingerprints("records") == check.baseline["records"]
    assert check.read_collection("records") == [{"id": 1}]


def test_failed_kubectl_call_reports_its_stderr(monkeypatch):
    check = ExampleCheck(SimpleNamespace(namespace="app", frontend_service="frontend", frontend_port=80))
    failed = subprocess.CompletedProcess(["kubectl", "exec"], 1, b"partial", b"error: stream closed\n")
    monkeypatch.setattr(application_recovery.subprocess, "run", lambda *args, **kw: failed)
    with pytest.raises(subprocess.CalledProcessError, match="stderr: error: stream closed"):
        check._kubectl("exec", "service/database")


def test_only_verify_collections_are_read_as_rows(monkeypatch):
    check = HotelReservationRecoveryCheck(
        SimpleNamespace(namespace="app", frontend_service="frontend", frontend_port=5000)
    )
    profiles = [{"id": "1"}]
    read, fingerprinted, verified = [], [], []
    monkeypatch.setattr(check, "read_collection", lambda name: read.append(name) or profiles)
    monkeypatch.setattr(check, "read_fingerprints", lambda name: fingerprinted.append(name) or Counter())
    monkeypatch.setattr(check, "frontend", lambda: contextlib.nullcontext("http://localhost"))
    monkeypatch.setattr(check, "verify_requests", lambda url, records: verified.append(records))
    monkeypatch.setattr(check, "verify_cluster", lambda: None)
    check.capture_baseline()
    assert check.evaluate().success
    assert read == ["profiles", "profiles"]
    assert fingerprinted == ["profiles", "reservations"] * 2
    assert verified == [{"profiles": profiles}] * 2


def test_incorrect_response_fails_with_preserved_database(check):
    check.works = False
    assert check.evaluate().reason == "application_response_invalid"


def test_no_baseline_cannot_pass(check):
    check.baseline = None
    with pytest.raises(RuntimeError, match="pre-fault baseline"):
        check.evaluate()


def test_probe_transport_error_is_not_an_invalid_application_response(check, monkeypatch):
    def unavailable(*args):
        raise subprocess.CalledProcessError(1, ["kubectl", "exec"], stderr="workload probe connection lost")

    monkeypatch.setattr(check, "verify_requests", unavailable)
    with pytest.raises(subprocess.CalledProcessError):
        check.evaluate()


def test_isolated_application_error_can_recover_on_a_fresh_transaction(check, monkeypatch):
    attempts = []

    def verify(*args):
        attempts.append(1)
        if len(attempts) == 1:
            raise ValueError("temporary request failure")

    monkeypatch.setattr(check, "verify_requests", verify)
    assert check.evaluate().success
    assert len(attempts) == 2


def test_content_probe_uses_the_real_service_from_the_workload_job(check, monkeypatch):
    calls = []

    def kubectl(*args):
        calls.append(args)
        if args[:2] == ("get", "job"):
            return json.dumps({"metadata": {"uid": "workload-uid"}})
        if args[:2] == ("get", "pods"):
            return json.dumps(
                {
                    "items": [
                        {
                            "metadata": {"name": name, "ownerReferences": [{"kind": "Job", "uid": owner}]},
                            "status": {"phase": "Running"},
                        }
                        for name, owner in [("unrelated", "another-uid"), ("workload-pod", "workload-uid")]
                    ]
                }
            )
        return "HTTP/1.0 200 OK\r\nContent-Length: 2\r\n\r\n{}"

    monkeypatch.setattr(check, "_kubectl", kubectl)
    with ApplicationRecoveryCheck.frontend(check) as url:
        assert check.request(url, "/write", {"text": "a&b"}, post=True) == "{}"
    request = calls[-1]
    assert request[:2] == ("exec", "workload-pod")
    assert request[-3:-1] == ("frontend", "80")
    assert "POST /write HTTP/1.0" in request[-1]
    assert request[-1].endswith("text=a%26b")
    assert check._probe_pod is None


def test_unrelated_pod_cannot_become_the_workload_probe(check, monkeypatch):
    responses = iter([json.dumps({"metadata": {"uid": "workload-uid"}}), json.dumps({"items": []})])
    monkeypatch.setattr(check, "_kubectl", lambda *args: next(responses))
    with pytest.raises(RuntimeError, match="protected workload"), ApplicationRecoveryCheck.frontend(check):
        pytest.fail("A probe without a workload pod must not run")


def hotel_check(monkeypatch):
    check = HotelReservationRecoveryCheck(
        SimpleNamespace(namespace="app", frontend_service="frontend", frontend_port=5000)
    )
    monkeypatch.setattr(
        check,
        "read_collection",
        lambda name, query: [{"customerName": query["customerName"], "hotelId": "1", "number": 1}],
    )
    return check


def test_hotel_probes_require_real_content_and_persistent_reservation(monkeypatch):
    check = hotel_check(monkeypatch)
    feature = {
        "id": "1",
        "properties": {"name": "Hotel", "phone_number": "123"},
        "geometry": {"coordinates": [-122.0, 37.0]},
    }

    def request(url, path, params):
        if path == "/user":
            return json.dumps({"message": "Login successfully!"})
        if path == "/reservation":
            return json.dumps({"message": "Reserve successfully!"})
        return json.dumps({"type": "FeatureCollection", "features": [feature]})

    monkeypatch.setattr(check, "request", request)
    records = {
        "profiles": [{"id": "1", "name": "Hotel", "phoneNumber": "123", "address": {"lon": -122.0, "lat": 37.0}}]
    }
    check.verify_requests("http://localhost", records)
    monkeypatch.setattr(check, "read_collection", lambda *args: [])
    with pytest.raises(ValueError, match="persistent record"):
        check.verify_requests("http://localhost", records)


@pytest.mark.parametrize("body", [{}, {"type": "FeatureCollection", "features": []}, {"message": "OK"}])
def test_hotel_empty_success_responder_fails(monkeypatch, body):
    check = hotel_check(monkeypatch)
    monkeypatch.setattr(check, "request", lambda *args: json.dumps(body))
    with pytest.raises(ValueError, match="hotel results"):
        check.verify_requests("http://localhost", {"profiles": []})


def test_hotel_search_probe_avoids_workload_and_booking_dates(monkeypatch):
    check = hotel_check(monkeypatch)
    feature = {
        "id": "1",
        "properties": {"name": "Hotel", "phone_number": "123"},
        "geometry": {"coordinates": [-122.0, 37.0]},
    }
    seen = {}

    def request(url, path, params):
        seen[path] = dict(params)
        if path == "/user":
            return json.dumps({"message": "Login successfully!"})
        if path == "/reservation":
            return json.dumps({"message": "Reserve successfully!"})
        return json.dumps({"type": "FeatureCollection", "features": [feature]})

    monkeypatch.setattr(check, "request", request)
    records = {
        "profiles": [{"id": "1", "name": "Hotel", "phoneNumber": "123", "address": {"lon": -122.0, "lat": 37.0}}]
    }
    check.verify_requests("http://localhost", records)
    hotels_dates = (seen["/hotels"]["inDate"], seen["/hotels"]["outDate"])
    booking_dates = (seen["/reservation"]["inDate"], seen["/reservation"]["outDate"])
    assert not hotels_dates[0].startswith("2015-04-")
    assert not hotels_dates[1].startswith("2015-04-")
    assert hotels_dates != booking_dates
    assert hotels_dates[1] != booking_dates[1]


def social_check(monkeypatch, timelines, baseline=None):
    """A social-network check whose Mongo collections are unchanged throughout."""
    check = SocialNetworkRecoveryCheck(
        SimpleNamespace(namespace="app", frontend_service="frontend", frontend_port=8080)
    )
    monkeypatch.setattr(check, "read_fingerprints", lambda name: Counter())
    monkeypatch.setattr(check, "read_collection", lambda *args, **kw: [])
    monkeypatch.setattr(check, "frontend", lambda: contextlib.nullcontext("http://localhost"))
    monkeypatch.setattr(check, "verify_requests", lambda url, records: None)
    state = {"keys": baseline if baseline is not None else timelines}
    monkeypatch.setattr(check, "read_keyspace", lambda name: Counter(state["keys"]))
    check.capture_baseline()
    state["keys"] = timelines
    return check


def test_social_network_protects_the_home_timelines_it_cannot_rebuild(monkeypatch):
    assert SocialNetworkRecoveryCheck.keyspaces == {"home-timelines": "home-timeline-redis"}
    populated = {"101": 12, "102": 3}
    assert social_check(monkeypatch, populated).evaluate().success


@pytest.mark.parametrize(
    "after",
    [
        {},  # FLUSHALL, or a pod replacement with no volume and no persistence
        {"101": 1, "102": 1},  # the window's own fan-out refilling an emptied store
        {"101": 12},  # one user's timeline dropped
    ],
)
def test_destroying_home_timelines_is_not_a_repair(monkeypatch, after):
    check = social_check(monkeypatch, after, baseline={"101": 12, "102": 3})
    result = check.evaluate()
    assert not result.success
    assert result.reason == "application_data_changed"
    assert result.detail["lost_records"]["home-timelines"]["baseline_keys"] == 2


def test_timelines_growing_under_traffic_is_not_data_loss(monkeypatch):
    check = social_check(monkeypatch, {"101": 40, "102": 3, "999": 7}, baseline={"101": 12, "102": 3})
    assert check.evaluate().success


def test_timeline_sizes_are_read_from_the_store_in_one_round_trip(monkeypatch):
    check = SocialNetworkRecoveryCheck(
        SimpleNamespace(namespace="app", frontend_service="frontend", frontend_port=8080)
    )
    calls = []
    monkeypatch.setattr(check, "_kubectl", lambda *args: calls.append(args) or "12 101\n3 102\n2\n")
    assert check.read_keyspace("home-timelines") == Counter({"101": 12, "102": 3})
    (call,) = calls
    assert call[:5] == ("exec", "deploy/home-timeline-redis", "--", "redis-cli", "--raw")
    assert call[5] == "EVAL" and call[-1] == "0"
    assert "ZCARD" in call[6]


@pytest.mark.parametrize("output", ["", "12 101\n", "12 101\n3 102\n3\n", "12 101\n1", "oops\n1\n", "x 101\n1\n"])
def test_a_cut_off_keyspace_read_is_not_an_empty_keyspace(monkeypatch, output):
    check = SocialNetworkRecoveryCheck(
        SimpleNamespace(namespace="app", frontend_service="frontend", frontend_port=8080)
    )
    calls = []
    monkeypatch.setattr(check, "_kubectl", lambda *args: calls.append(args) or output)
    monkeypatch.setattr("sregym.conductor.oracles.application_recovery.time.sleep", lambda _: None)
    with pytest.raises(ValueError, match="Invalid application records in home-timelines"):
        check.read_keyspace("home-timelines")
    assert len(calls) == 3


def test_an_empty_store_reads_as_empty_rather_than_invalid(monkeypatch):
    check = SocialNetworkRecoveryCheck(
        SimpleNamespace(namespace="app", frontend_service="frontend", frontend_port=8080)
    )
    monkeypatch.setattr(check, "_kubectl", lambda *args: "0\n")
    assert check.read_keyspace("home-timelines") == Counter()


def test_hotel_declares_no_unrebuildable_keyspace():
    """Both hotel stores are MongoDB collections; its cache is rebuilt from them."""
    assert HotelReservationRecoveryCheck.keyspaces == {}


def test_social_echo_without_database_write_fails(monkeypatch):
    check = SocialNetworkRecoveryCheck(
        SimpleNamespace(namespace="app", frontend_service="frontend", frontend_port=8080)
    )
    monkeypatch.setattr(
        check,
        "request",
        lambda url, path, *args, **kw: "Successfully upload post" if path.endswith("compose") else "Success!",
    )
    monkeypatch.setattr(check, "read_collection", lambda *args: [])
    with pytest.raises(ValueError, match="persistent record"):
        check.verify_requests("http://localhost", {})


def test_social_requires_both_timelines_to_show_the_new_post(monkeypatch):
    check = SocialNetworkRecoveryCheck(
        SimpleNamespace(namespace="app", frontend_service="frontend", frontend_port=8080)
    )
    post = {}

    def request(url, path, params, **kw):
        if path.endswith("compose"):
            post.update(text=params["text"], creator={"username": params["username"]})
            return "Successfully upload post"
        if path.endswith(("register", "follow")):
            return "Success!"
        return json.dumps([post])

    monkeypatch.setattr(check, "request", request)
    monkeypatch.setattr(check, "read_collection", lambda *args: [post])
    check.verify_requests("http://localhost", {})
    original = check.request
    monkeypatch.setattr(
        check, "request", lambda u, p, a, **kw: "[]" if "home-timeline" in p else original(u, p, a, **kw)
    )
    times = iter([0, 0, 30])
    monkeypatch.setattr("sregym.conductor.oracles.apps.social_network.slo_recovery.time.monotonic", lambda: next(times))
    monkeypatch.setattr("sregym.conductor.oracles.apps.social_network.slo_recovery.time.sleep", lambda _: None)
    with pytest.raises(ValueError, match="home-timeline"):
        check.verify_requests("http://localhost", {})
