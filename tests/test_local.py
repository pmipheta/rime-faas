import pytest

from rime_faas.local import (
    DEFAULT_PORT,
    LocalStackError,
    down_local_stack,
    ensure_env_file,
    find_project_root,
    parse_dotenv,
    resolve_project_root,
    up_local_stack,
    wait_for_health,
)


def make_checkout(root, example=True):
    (root / "docker").mkdir(parents=True, exist_ok=True)
    (root / "docker" / "runtime-python.Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    (root / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    if example:
        (root / ".env.example").write_text(
            "RIME_ADMIN_TOKEN=replace-with-a-long-random-admin-token\n"
            "RIME_WORKER_TOKEN=replace-with-a-different-long-random-worker-token\n"
            "RIME_PUBLIC_READ=true\n"
            "# local tuning\n",
            encoding="utf-8",
        )
    return root


def test_parse_dotenv_handles_comments_quotes_and_export():
    text = "\n# comment\nA=1\nexport B = 'two words'\nC=\"three=4\"\nD=\nnot a pair\nE = x \n"
    assert parse_dotenv(text) == {
        "A": "1",
        "B": "two words",
        "C": "three=4",
        "D": "",
        "E": "x",
    }


def test_parse_dotenv_strips_utf8_bom_written_by_windows_editors():
    assert parse_dotenv("\ufeffRIME_URL=http://127.0.0.1:17650\nRIME_ADMIN_TOKEN=token\n") == {
        "RIME_URL": "http://127.0.0.1:17650",
        "RIME_ADMIN_TOKEN": "token",
    }


def test_ensure_env_file_repairs_tokens_in_bom_file_without_duplicates(tmp_path):
    root = make_checkout(tmp_path)
    env_path = root / ".env"
    env_path.write_text(
        "\ufeffRIME_ADMIN_TOKEN=replace-with-a-long-random-admin-token\n"
        "RIME_WORKER_TOKEN=replace-with-a-different-long-random-worker-token\n",
        encoding="utf-8",
    )
    tokens = iter(["bom-admin", "bom-worker"])
    ensure_env_file(root, token_factory=lambda: next(tokens))
    text = env_path.read_text(encoding="utf-8")
    assert text.count("RIME_ADMIN_TOKEN=") == 1
    assert text.count("RIME_WORKER_TOKEN=") == 1
    env = parse_dotenv(text)
    assert env["RIME_ADMIN_TOKEN"] == "bom-admin"
    assert env["RIME_WORKER_TOKEN"] == "bom-worker"


def test_find_project_root_walks_up_and_requires_compose_and_dockerfile(tmp_path):
    root = make_checkout(tmp_path / "repo")
    nested = root / "examples" / "hello"
    nested.mkdir(parents=True)
    assert find_project_root(nested) == root.resolve()
    partial = tmp_path / "partial-checkout"
    partial.mkdir()
    (partial / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    # Only a Compose file is not enough; the walk continues past it.
    assert find_project_root(partial) != partial.resolve()


def test_resolve_project_root_finds_editable_checkout_from_subdirectory(tmp_path, monkeypatch):
    root = make_checkout(tmp_path / "repo")
    nested = root / "sub"
    nested.mkdir()
    monkeypatch.chdir(nested)
    assert resolve_project_root() == root.resolve()


def test_ensure_env_file_creates_from_example_with_random_tokens(tmp_path):
    root = make_checkout(tmp_path)
    tokens = iter(["admin-token-1", "worker-token-2"])
    path, changed = ensure_env_file(root, token_factory=lambda: next(tokens))
    assert changed is True
    assert path == root / ".env"
    text = path.read_text(encoding="utf-8")
    env = parse_dotenv(text)
    assert env["RIME_ADMIN_TOKEN"] == "admin-token-1"
    assert env["RIME_WORKER_TOKEN"] == "worker-token-2"
    assert env["RIME_PUBLIC_READ"] == "true"
    assert "# local tuning" in text


def test_ensure_env_file_preserves_valid_existing_file(tmp_path):
    root = make_checkout(tmp_path)
    env_path = root / ".env"
    original = (
        "# mine\n"
        "RIME_ADMIN_TOKEN=admin-keep\n"
        "RIME_WORKER_TOKEN=worker-keep\n"
        "RIME_PUBLIC_READ=false\n"
    )
    env_path.write_text(original, encoding="utf-8")

    def boom():
        raise AssertionError("should not generate tokens for a valid env file")

    path, changed = ensure_env_file(root, token_factory=boom)
    assert path == env_path
    assert changed is False
    assert env_path.read_text(encoding="utf-8") == original


def test_ensure_env_file_repairs_placeholders_and_keeps_other_settings(tmp_path):
    root = make_checkout(tmp_path)
    env_path = root / ".env"
    env_path.write_text(
        "RIME_ADMIN_TOKEN=replace-with-a-long-random-admin-token\n"
        "RIME_WORKER_TOKEN=replace-with-a-different-long-random-worker-token\n"
        "RIME_PUBLIC_READ=false\n"
        "# keep me\n",
        encoding="utf-8",
    )
    tokens = iter(["new-admin", "new-worker"])
    path, changed = ensure_env_file(root, token_factory=lambda: next(tokens))
    assert changed is True
    text = env_path.read_text(encoding="utf-8")
    env = parse_dotenv(text)
    assert env["RIME_ADMIN_TOKEN"] == "new-admin"
    assert env["RIME_WORKER_TOKEN"] == "new-worker"
    assert env["RIME_PUBLIC_READ"] == "false"
    assert "# keep me" in text


def test_ensure_env_file_keeps_admin_and_adds_missing_worker(tmp_path):
    root = make_checkout(tmp_path)
    env_path = root / ".env"
    env_path.write_text("RIME_ADMIN_TOKEN=admin-keep\n", encoding="utf-8")
    path, changed = ensure_env_file(root, token_factory=lambda: "worker-generated")
    assert changed is True
    env = parse_dotenv(env_path.read_text(encoding="utf-8"))
    assert env["RIME_ADMIN_TOKEN"] == "admin-keep"
    assert env["RIME_WORKER_TOKEN"] == "worker-generated"


def test_ensure_env_file_replaces_duplicate_admin_and_worker_tokens(tmp_path):
    root = make_checkout(tmp_path)
    env_path = root / ".env"
    env_path.write_text(
        "RIME_ADMIN_TOKEN=same-token\nRIME_WORKER_TOKEN=same-token\n", encoding="utf-8"
    )
    tokens = iter(["same-token", "different-worker", "different-worker"])
    path, changed = ensure_env_file(root, token_factory=lambda: next(tokens))
    assert changed is True
    env = parse_dotenv(env_path.read_text(encoding="utf-8"))
    assert env["RIME_ADMIN_TOKEN"] == "same-token"
    assert env["RIME_WORKER_TOKEN"] == "different-worker"


def test_ensure_env_file_without_example_writes_minimal_env(tmp_path):
    root = make_checkout(tmp_path, example=False)
    tokens = iter(["a-token", "w-token"])
    path, changed = ensure_env_file(root, token_factory=lambda: next(tokens))
    assert changed is True
    env = parse_dotenv(path.read_text(encoding="utf-8"))
    assert env["RIME_ADMIN_TOKEN"] == "a-token"
    assert env["RIME_WORKER_TOKEN"] == "w-token"
    assert env["RIME_PUBLIC_READ"] == "true"


def test_wait_for_health_polls_until_healthy_then_times_out():
    clock = {"now": 0.0}
    slept = []

    def sleep(seconds):
        slept.append(seconds)
        clock["now"] += seconds

    calls = []

    def probe(url):
        calls.append(url)
        return len(calls) == 3

    assert (
        wait_for_health(
            "http://127.0.0.1:16000",
            probe=probe,
            timeout=5.0,
            interval=0.5,
            sleep=sleep,
            monotonic=lambda: clock["now"],
        )
        is True
    )
    assert calls == ["http://127.0.0.1:16000"] * 3
    assert slept == [0.5, 0.5]

    clock["now"] = 0.0
    assert (
        wait_for_health(
            "http://127.0.0.1:16000",
            probe=lambda url: False,
            timeout=1.0,
            interval=0.25,
            sleep=sleep,
            monotonic=lambda: clock["now"],
        )
        is False
    )


def test_up_local_stack_builds_runtime_starts_compose_and_waits_for_health(tmp_path):
    root = make_checkout(tmp_path)
    calls = []

    def runner(args, cwd):
        calls.append((list(args), cwd))
        return 0

    messages = []
    seen_urls = []

    def probe(url):
        seen_urls.append(url)
        return True

    stack = up_local_stack(
        root,
        runner=runner,
        probe=probe,
        sleep=lambda seconds: None,
        out=messages.append,
        health_timeout=1.0,
    )
    assert stack.project_root == root.resolve()
    assert stack.url == f"http://127.0.0.1:{DEFAULT_PORT}"
    assert stack.port == DEFAULT_PORT
    assert stack.env_changed is True
    assert [args for args, _ in calls] == [
        ["docker", "--version"],
        ["docker", "compose", "version"],
        [
            "docker",
            "build",
            "-f",
            "docker/runtime-python.Dockerfile",
            "-t",
            "rime-runtime-python:local",
            ".",
        ],
        ["docker", "compose", "up", "-d", "--build"],
    ]
    assert all(cwd == root.resolve() for _, cwd in calls)
    assert seen_urls == [stack.url]
    assert messages
    env = parse_dotenv((root / ".env").read_text(encoding="utf-8"))
    assert not env["RIME_ADMIN_TOKEN"].startswith("replace-with")
    assert env["RIME_ADMIN_TOKEN"] != env["RIME_WORKER_TOKEN"]


def test_up_local_stack_no_build_and_custom_port_from_dotenv(tmp_path):
    root = make_checkout(tmp_path)
    (root / ".env").write_text(
        "RIME_ADMIN_TOKEN=admin-keep\nRIME_WORKER_TOKEN=worker-keep\nRIME_PORT=17002\n",
        encoding="utf-8",
    )
    calls = []
    seen_urls = []

    def runner(args, cwd):
        calls.append(list(args))
        return 0

    stack = up_local_stack(
        root,
        runner=runner,
        probe=lambda url: seen_urls.append(url) or True,
        sleep=lambda seconds: None,
        out=lambda message: None,
        build=False,
        health_timeout=1.0,
    )
    assert stack.url == "http://127.0.0.1:17002"
    assert stack.port == 17002
    assert stack.env_changed is False
    assert calls == [
        ["docker", "--version"],
        ["docker", "compose", "version"],
        ["docker", "compose", "up", "-d"],
    ]
    assert seen_urls == ["http://127.0.0.1:17002"]


def test_up_local_stack_reports_missing_docker(tmp_path):
    root = make_checkout(tmp_path)
    calls = []

    def runner(args, cwd):
        calls.append(list(args))
        return 1

    with pytest.raises(LocalStackError, match="Docker is not available"):
        up_local_stack(
            root, runner=runner, probe=lambda url: True, sleep=lambda s: None, out=lambda m: None
        )
    assert calls == [["docker", "--version"]]


def test_up_local_stack_reports_build_and_compose_failures(tmp_path):
    root = make_checkout(tmp_path)

    def build_runner(args, cwd):
        return 1 if args[:2] == ["docker", "build"] else 0

    with pytest.raises(LocalStackError, match="failed to build"):
        up_local_stack(
            root,
            runner=build_runner,
            probe=lambda url: True,
            sleep=lambda s: None,
            out=lambda m: None,
        )

    def up_runner(args, cwd):
        return 1 if args[:3] == ["docker", "compose", "up"] else 0

    with pytest.raises(LocalStackError, match="docker compose up failed"):
        up_local_stack(
            root,
            runner=up_runner,
            probe=lambda url: True,
            sleep=lambda s: None,
            out=lambda m: None,
        )


def test_up_local_stack_times_out_when_unhealthy(tmp_path):
    root = make_checkout(tmp_path)
    clock = {"now": 0.0}

    def sleep(seconds):
        clock["now"] += seconds

    with pytest.raises(LocalStackError, match="did not become healthy"):
        up_local_stack(
            root,
            runner=lambda args, cwd: 0,
            probe=lambda url: False,
            sleep=sleep,
            monotonic=lambda: clock["now"],
            out=lambda m: None,
            health_timeout=1.0,
            health_interval=0.25,
        )


def test_down_local_stack_stops_and_optionally_removes_volumes(tmp_path):
    root = make_checkout(tmp_path)
    calls = []

    def runner(args, cwd):
        calls.append((list(args), cwd))
        return 0

    down_local_stack(root, runner=runner, out=lambda m: None)
    down_local_stack(root, runner=runner, volumes=True, out=lambda m: None)
    assert [args for args, _ in calls] == [
        ["docker", "compose", "down"],
        ["docker", "compose", "down", "--volumes"],
    ]
    assert all(cwd == root.resolve() for _, cwd in calls)
