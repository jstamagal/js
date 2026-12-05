"""A session removed while the catalog catches up cannot abort it, and
listing creates no session directories."""

import json

import index_entries

from js import memory, paths, session_binary, session_catalog, session_index


def test_a_session_gone_between_the_walk_and_its_parse_leaves_its_neighbours(tmp_path, monkeypatch):
    root = paths.sessions_root()
    made = [root / "-proj" / name / "session.jsonl" for name in ("a", "b", "c")]
    for path in made:
        session_catalog.record_session_start(path, cwd=tmp_path, agent="agent")
        memory.append_message(path, {"role": "user", "content": path.parent.name})
    session_index.reset()
    victim = made[1]
    real_run = session_binary.run_json

    def walk_then_remove(args):
        found = real_run(args)
        victim.unlink()
        return found

    monkeypatch.setattr(session_binary, "run_json", walk_then_remove)
    directories = {path for path in root.rglob("*") if path.is_dir()}

    session_index.catch_up()
    monkeypatch.setattr(session_binary, "run_json", real_run)

    assert set(index_entries.by_path()) == {str(made[0].resolve()), str(made[2].resolve())}
    records = json.loads(session_binary.run_text(["list", "--home", str(paths.home())]))
    assert sorted(record["path"] for record in records) == [str(made[0]), str(made[2])]
    assert all(record["user_turns"] == 1 and record["agent"] == "agent" for record in records)
    assert {path for path in root.rglob("*") if path.is_dir()} == directories


def test_listing_a_home_without_sessions_makes_none():
    session_index.catch_up()
    assert json.loads(session_binary.run_text(["list", "--home", str(paths.home())])) == []
    assert not paths.sessions_root().exists()
