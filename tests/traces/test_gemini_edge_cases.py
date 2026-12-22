"""Edge-case coverage for the Gemini CLI -> ATIF v2 adapter."""

import json
from pathlib import Path

import atif

from atif_converter.adapters import gemini


def _steps(doc):
    return doc.trajectories[0].steps


def _texts(steps):
    return [c.text for s in steps for c in s.content if c.type == "text"]


def _run_dir(tmp_path: Path) -> Path:
    d = tmp_path / "results" / "b" / "gemini" / "p_hotel_reservation" / "run_1"
    (d / "sessions" / "2026" / "07" / "05").mkdir(parents=True, exist_ok=True)
    return d


def _write_session(run_dir: Path, obj_or_lines) -> None:
    p = run_dir / "sessions" / "2026" / "07" / "05" / "session-x.json"
    if isinstance(obj_or_lines, list):
        p.write_text("\n".join(json.dumps(x) for x in obj_or_lines) + "\n")
    else:
        p.write_text(json.dumps(obj_or_lines))


def _session_file(run_dir: Path) -> Path:
    return run_dir / "sessions" / "2026" / "07" / "05" / "session-x.json"


def test_no_sessions_dir_returns_none(tmp_path):
    d = tmp_path / "results" / "b" / "gemini" / "p" / "run_1"
    d.mkdir(parents=True)
    assert gemini.convert_file(_session_file(d)) is None


def test_empty_session_returns_none(tmp_path):
    run_dir = _run_dir(tmp_path)
    _write_session(run_dir, {"sessionId": "x", "messages": []})
    assert gemini.convert_file(_session_file(run_dir)) is None


def test_empty_file_returns_none(tmp_path):
    run_dir = _run_dir(tmp_path)
    (run_dir / "sessions" / "2026" / "07" / "05" / "session-x.json").write_text("")
    assert gemini.convert_file(_session_file(run_dir)) is None


def test_tool_call_with_no_result(tmp_path):
    run_dir = _run_dir(tmp_path)
    _write_session(
        run_dir,
        {
            "sessionId": "x",
            "messages": [
                {"type": "user", "content": "go"},
                {
                    "type": "gemini",
                    "content": "",
                    "toolCalls": [{"id": "c1", "name": "run_shell", "args": {"command": "x"}}],
                },
            ],
        },
    )
    action = _steps(gemini.convert_file(_session_file(run_dir)))[1].actions[0]
    assert action.action_id == "c1"
    # The action exists but has no output yet.
    assert action.output == []


def test_gemini_message_without_tokens(tmp_path):
    run_dir = _run_dir(tmp_path)
    _write_session(
        run_dir,
        {"sessionId": "x", "messages": [{"type": "gemini", "content": "hi"}]},
    )
    doc = gemini.convert_file(_session_file(run_dir))
    assert _steps(doc)[0].metrics is None
    assert doc.trajectories[0].trajectory.final_metrics.total_input_tokens is None


def test_content_as_parts_list(tmp_path):
    run_dir = _run_dir(tmp_path)
    _write_session(
        run_dir,
        {
            "sessionId": "x",
            "messages": [
                {"type": "user", "content": [{"text": "line1"}, {"text": "line2"}]},
            ],
        },
    )
    # user-only session -> at least one user step
    assert _texts(_steps(gemini.convert_file(_session_file(run_dir)))) == ["line1\nline2"]


def test_image_part_folds_to_placeholder(tmp_path):
    run_dir = _run_dir(tmp_path)
    _write_session(
        run_dir,
        {
            "sessionId": "x",
            "messages": [
                {"type": "user", "content": "screenshot?"},
                {
                    "type": "gemini",
                    "content": "",
                    "toolCalls": [
                        {
                            "id": "c1",
                            "name": "capture",
                            "args": {},
                            "result": [
                                {
                                    "functionResponse": {
                                        "response": {"output": "done"},
                                        "parts": [{"inlineData": {"mimeType": "image/png", "data": "AAAA"}}],
                                    }
                                }
                            ],
                        }
                    ],
                },
            ],
        },
    )
    action = _steps(gemini.convert_file(_session_file(run_dir)))[1].actions[0]
    assert action.output[0].text == "done\n[image]"


def test_jsonl_rewind_drops_rewound_messages(tmp_path):
    run_dir = _run_dir(tmp_path)
    _write_session(
        run_dir,
        [
            {"$set": {"sessionId": "s"}},
            {"type": "user", "id": "m1", "content": "first"},
            {"type": "gemini", "id": "m2", "content": "bad path"},
            {"$rewindTo": "m2"},  # drops m2 (and everything from it)
            {"type": "gemini", "id": "m3", "content": "good path"},
        ],
    )
    msgs = _texts(_steps(gemini.convert_file(_session_file(run_dir))))
    assert "bad path" not in msgs
    assert "good path" in msgs
    assert "first" in msgs


def test_malformed_jsonl_line_skipped(tmp_path):
    run_dir = _run_dir(tmp_path)
    p = run_dir / "sessions" / "2026" / "07" / "05" / "session-x.json"
    p.write_text(
        json.dumps({"$set": {"sessionId": "s"}}) + "\n"
        "this is not json {\n" + json.dumps({"type": "user", "id": "m1", "content": "hi"}) + "\n"
    )
    doc = gemini.convert_file(_session_file(run_dir))
    assert doc is not None
    assert _texts(_steps(doc)) == ["hi"]


def test_standalone_extra_unset(tmp_path):
    run_dir = _run_dir(tmp_path)
    _write_session(run_dir, {"sessionId": "x", "messages": [{"type": "user", "content": "hi"}]})
    assert gemini.convert_file(_session_file(run_dir)).trajectories[0].trajectory.extensions is None


def test_roundtrip_with_tool_and_reasoning(tmp_path):
    run_dir = _run_dir(tmp_path)
    _write_session(
        run_dir,
        {
            "sessionId": "x",
            "messages": [
                {"type": "user", "content": "go"},
                {
                    "type": "gemini",
                    "content": "ok",
                    "thoughts": [{"description": "thinking"}],
                    "toolCalls": [
                        {
                            "id": "c1",
                            "name": "t",
                            "args": {},
                            "result": [{"functionResponse": {"response": {"output": "r"}}}],
                        }
                    ],
                    "tokens": {"input": 10, "output": 5, "cached": 0, "thoughts": 2, "tool": 1},
                },
            ],
        },
    )
    doc = gemini.convert_file(_session_file(run_dir))
    assert not [f for f in atif.validate_document(doc) if f.severity == atif.Severity.ERROR]
    agent = _steps(doc)[1]
    assert agent.metrics.reasoning_tokens == 2
    assert agent.extensions[gemini.GEMINI_EXTENSION] == {"tool_tokens": 1}
    path = tmp_path / "out.atif.jsonl"
    atif.dump(doc, path)
    assert atif.dumps(atif.load(path)) == atif.dumps(doc)


def test_jsonl_message_update_applied(tmp_path):
    """A message_update record merges tokens + a tool call into an existing message."""
    run_dir = _run_dir(tmp_path)
    _write_session(
        run_dir,
        [
            {"$set": {"sessionId": "s"}},
            {"type": "user", "id": "m1", "content": "go"},
            {"type": "gemini", "id": "m2", "content": "patching"},
            {
                "type": "message_update",
                "id": "m2",
                "tokens": {"input": 800, "output": 20, "cached": 0, "thoughts": 10, "tool": 0},
                "toolCalls": [
                    {
                        "id": "c1",
                        "name": "run_shell",
                        "args": {"command": "kubectl patch"},
                        "result": [{"functionResponse": {"response": {"output": "patched"}}}],
                    }
                ],
            },
        ],
    )
    agent = next(s for s in _steps(gemini.convert_file(_session_file(run_dir))) if s.source == "agent")
    assert agent.actions[0].action_id == "c1"
    assert agent.actions[0].output[0].text == "patched"
    # output = output + thoughts = 20 + 10; input = input + tool = 800 + 0
    assert agent.metrics.output_tokens == 30
    assert agent.metrics.reasoning_tokens == 10
    assert agent.metrics.input_tokens == 800


def test_missing_and_repeated_tool_ids_become_unique(tmp_path):
    """v2 needs non-empty action ids, unique across the trajectory."""
    run_dir = _run_dir(tmp_path)
    call = {"type": "gemini", "content": "", "toolCalls": [{"id": "c1", "name": "t"}, {"name": "t"}]}
    _write_session(run_dir, {"sessionId": "x", "messages": [call, call]})
    doc = gemini.convert_file(_session_file(run_dir))
    ids = [a.action_id for s in _steps(doc) for a in s.actions]
    assert len(ids) == 4 and len(set(ids)) == 4 and all(ids)
    assert not [f for f in atif.validate_document(doc) if f.severity == atif.Severity.ERROR]
