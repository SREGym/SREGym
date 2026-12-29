"""The customers count successful chat operations and the push receiver records their actual destination."""

import json
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from sregym.service.apps.mattermost.runtime import chat_customers as chat
from sregym.service.apps.mattermost.runtime import push_receiver as push

POST = {"id": "p", "channel_id": "dm", "user_id": "phone", "message": "On my way."}


@pytest.fixture
def workload(tmp_path, monkeypatch):
    monkeypatch.setattr(chat, "STATE", tmp_path)
    monkeypatch.setattr(chat, "counters", dict.fromkeys(chat.COUNTERS, 0))
    monkeypatch.setattr(chat, "slots", threading.BoundedSemaphore(1))
    assert chat.slots.acquire(blocking=False)
    return {
        "base": "https://chat",
        "senders": [{"user_id": "desk", "token": "session", "channels": ["dm"]}],
        "devices": {"dm": "fcm-device-0002"},
    }


@pytest.mark.parametrize(
    "response",
    [
        None,
        [],
        {"status": "OK"},
        {"order": [], "posts": {}},
        {"order": "p", "posts": {"p": POST}},
        {"order": ["p"], "posts": [POST]},
        {"order": [["p"]], "posts": {"p": POST}},
        {"order": ["p", "p"], "posts": {"p": POST}},
        {"order": ["p", "q"], "posts": {"p": POST}},
        {"order": ["p"], "posts": {"p": None}},
        {"order": ["p"], "posts": {"p": {**POST, "id": "q"}}},
        {"order": ["p"], "posts": {"p": {**POST, "message": None}}},
        {"order": ["p"], "posts": {"p": {**POST, "user_id": " "}}},
        {"order": ["p"], "posts": {"p": POST, "q": {**POST, "id": "q", "channel_id": "other"}}},
        {"order": ["p", "q"], "posts": {"p": POST, "q": {**POST, "id": "q", "channel_id": "other"}}},
    ],
)
def test_a_success_status_cannot_substitute_for_the_requested_history(workload, response):
    with patch.object(chat, "call", return_value=(200, response)):
        chat.read(None, workload)
    assert chat.counters["failed"] == 1
    assert chat.counters["served"] == 0


@pytest.mark.parametrize("status, outcome", [(200, "served"), (503, "shed"), (0, "failed")])
def test_read_counts_success_and_transport_outcomes(workload, status, outcome):
    with patch.object(chat, "call", return_value=(status, {"order": ["p"], "posts": {"p": POST}})):
        chat.read(None, workload)
    assert chat.counters[outcome] == 1


@pytest.mark.parametrize(
    "change",
    [{"id": ""}, {"id": 42}, {"user_id": "other"}, {"channel_id": "other"}, {"message": "different"}],
)
def test_bad_create_response_is_neither_served_nor_recorded(workload, change):
    def reply(context, base, method, path, token, body):
        return 201, {**body, "id": "new", "user_id": "desk", **change}

    with patch.object(chat, "call", side_effect=reply):
        chat.message(None, workload)
    assert chat.counters["failed"] == 1
    assert chat.counters["served"] == chat.counters["messages_posted"] == 0
    assert not (chat.STATE / "posts.jsonl").exists()


@pytest.mark.parametrize("status, body, outcome", [(201, None, "failed"), (201, ["id"], "failed"), (503, None, "shed")])
def test_unusable_create_response_is_not_recorded(workload, status, body, outcome):
    with patch.object(chat, "call", return_value=(status, body)):
        chat.message(None, workload)
    assert chat.counters[outcome] == 1
    assert chat.counters["served"] == chat.counters["messages_posted"] == 0
    assert not (chat.STATE / "posts.jsonl").exists()


def test_expected_and_actual_device_are_recorded_independently(workload, monkeypatch, tmp_path):
    def reply(context, base, method, path, token, body):
        return 201, {**body, "id": "new", "user_id": "desk"}

    with patch.object(chat, "call", side_effect=reply):
        chat.message(None, workload)
    assert chat.counters["served"] == chat.counters["messages_posted"] == 1
    posted = json.loads((tmp_path / "posts.jsonl").read_text())
    assert posted["sequence"] == chat.counters["messages_posted"]
    assert posted["post_id"] == "new" and posted["device"] == "fcm-device-0002"

    monkeypatch.setattr(push, "STATE", tmp_path)
    monkeypatch.setattr(push, "counters", dict.fromkeys(push.counters, 0))
    monkeypatch.setattr(push, "seen", set())
    message = {"token": "fcm-device-0001", "data": {"ack_id": "ack", "post_id": "new"}}
    assert push.deliver(message)
    assert not push.deliver(message)
    received = json.loads((tmp_path / "deliveries.jsonl").read_text())
    assert received["post_id"] == "new" and received["device"] == "fcm-device-0001"


def test_seed_pairs_each_dm_with_its_phone_and_starts_only_empty_conversations_from_the_phone(monkeypatch):
    with patch.object(Path, "read_text", return_value="test"):
        from sregym.service.apps.mattermost.runtime import workload_seed as seed

    devices, messages = {}, []

    def call(method, path, body, token=None):
        if path == "/api/v4/users/login":
            user = body["login_id"]
            if "device_id" in body:
                devices[user] = body["device_id"]
            return {"id": user}, {"Token": "session-" + user}
        if path == "/api/v4/channels/direct":
            desk, phone = body
            return {"id": desk + "/" + phone, "last_post_at": 10 if phone == "phone-02" else 0}, {}
        assert path == "/api/v4/posts"
        messages.append((token, body["channel_id"]))
        return {**body, "id": "intro"}, {}

    monkeypatch.setattr(seed, "ensure_user", lambda name: None)
    monkeypatch.setattr(seed, "call", call)
    customers = seed.seed(2, 2, 1, "https://chat")
    assert messages == [("session-phone-01", "desk-01/phone-01")]
    for sender in customers["senders"]:
        (channel,) = sender["channels"]
        _, phone = channel.split("/")
        assert devices[phone] == "android_rn-v2:" + customers["devices"][channel]
