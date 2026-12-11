from types import SimpleNamespace

from mini_deerflow.sandbox.workspace import ThreadDataMiddleware


def test_paths_reuse_and_identity_isolation(tmp_path):
    middleware = ThreadDataMiddleware(tmp_path)

    def paths(user, thread):
        return middleware.before_agent(
            {}, SimpleNamespace(context={"user_id": user, "thread_id": thread})
        )["thread_data"]

    first = paths("a", "x")
    assert first == paths("a", "x")
    assert first != paths("b", "x")
    assert first != paths("a", "y")
    from pathlib import Path

    assert all(Path(p).is_dir() for p in first.values())
    assert all(
        Path(p).is_relative_to(tmp_path) for p in paths("../", "../../").values()
    )
