import pytest
from pydantic import ValidationError

from rime_faas.models import (
    MAX_CODE_BYTES,
    MAX_IMAGE_LENGTH,
    MAX_TIMEOUT_SECONDS,
    PublishFunctionRequest,
    validate_function_name,
    validate_python_source,
)

VALID_CODE = "def handler(event, context):\n    return event\n"
VALID_ASYNC_CODE = "async def handler(event, context):\n    return {'ok': True}\n"
DIGEST_IMAGE = "ghcr.io/acme/fn@sha256:" + "a" * 64


def make_request(**overrides: object) -> PublishFunctionRequest:
    data: dict[str, object] = {"runtime": "python", "code": VALID_CODE}
    data.update(overrides)
    return PublishFunctionRequest(**data)


def test_valid_python_defaults() -> None:
    request = make_request()
    assert request.code == VALID_CODE
    assert request.image is None
    assert request.description == ""
    assert request.timeout_seconds == 300
    assert request.idle_ttl_seconds == 300
    assert request.memory_mb == 256
    assert request.cpu == 0.5
    assert request.max_concurrency == 2
    assert request.gpu == 0
    assert request.stateful is False
    assert request.state_domain is None
    assert request.public_invoke is False
    assert request.env == {}


def test_valid_async_handler() -> None:
    assert make_request(code=VALID_ASYNC_CODE).code == VALID_ASYNC_CODE


def test_valid_image_by_digest() -> None:
    request = make_request(runtime="image", image=DIGEST_IMAGE, code=None)
    assert request.image == DIGEST_IMAGE
    assert request.code is None


def test_valid_image_by_tag_is_allowed() -> None:
    request = make_request(runtime="image", image="ghcr.io/acme/fn:latest", code=None)
    assert request.image == "ghcr.io/acme/fn:latest"


@pytest.mark.parametrize(
    "overrides",
    [
        {"runtime": "python", "code": VALID_CODE, "image": DIGEST_IMAGE},
        {"runtime": "python", "code": None, "image": DIGEST_IMAGE},
        {"runtime": "image", "code": VALID_CODE, "image": DIGEST_IMAGE},
        {"runtime": "image", "code": None, "image": None},
        {"runtime": "image", "image": "ghcr.io/acme/fn with space"},
        {"runtime": "image", "image": ""},
        {"runtime": "image", "image": "x" * (MAX_IMAGE_LENGTH + 1)},
    ],
)
def test_runtime_source_combinations_rejected(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        make_request(**overrides)


def test_code_missing_or_bad_handler_rejected() -> None:
    for code in ["x = 1\n", "def other(event, context):\n    return 1\n", "def handler(:\n"]:
        with pytest.raises(ValidationError):
            make_request(code=code)


def test_nested_handler_is_not_enough() -> None:
    code = "def outer():\n    def handler(event, context):\n        return 1\n    return handler\n"
    with pytest.raises(ValidationError):
        make_request(code=code)


def test_code_size_limit() -> None:
    with pytest.raises(ValidationError):
        make_request(code=VALID_CODE + "#" * MAX_CODE_BYTES)


def test_validate_python_source_returns_source() -> None:
    assert validate_python_source(VALID_CODE) == VALID_CODE


@pytest.mark.parametrize(
    "kwargs",
    [
        {"timeout_seconds": 0},
        {"timeout_seconds": MAX_TIMEOUT_SECONDS + 0.01},
        {"idle_ttl_seconds": 0},
        {"idle_ttl_seconds": 86400.01},
        {"memory_mb": 31},
        {"memory_mb": 8193},
        {"cpu": 0.04},
        {"cpu": 8.01},
        {"gpu": -1},
        {"gpu": 9},
        {"max_concurrency": 0},
        {"max_concurrency": 101},
        {"description": "x" * 501},
    ],
)
def test_numeric_and_description_bounds(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        make_request(**kwargs)


def test_maximum_timeout_and_idle_ttl_allowed() -> None:
    request = make_request(timeout_seconds=MAX_TIMEOUT_SECONDS, idle_ttl_seconds=86400)
    assert request.timeout_seconds == 86400


def test_stateful_requires_state_domain_and_defaults_to_one_concurrency() -> None:
    request = make_request(stateful=True, state_domain="local")
    assert request.max_concurrency == 1
    assert request.state_domain == "local"


def test_stateful_with_explicit_concurrency_one_is_allowed() -> None:
    request = make_request(stateful=True, state_domain="local", max_concurrency=1)
    assert request.max_concurrency == 1


@pytest.mark.parametrize(
    "kwargs",
    [
        {"stateful": True},
        {"stateful": True, "state_domain": "local", "max_concurrency": 2},
        {"stateful": False, "state_domain": "local"},
        {"stateful": True, "state_domain": "Local Domain"},
        {"stateful": True, "state_domain": "-bad"},
        {"stateful": True, "state_domain": "x" * 65},
    ],
)
def test_stateful_rule_violations(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        make_request(**kwargs)


def test_stateful_image_function_valid() -> None:
    request = make_request(
        runtime="image",
        image=DIGEST_IMAGE,
        code=None,
        stateful=True,
        state_domain="local",
    )
    assert request.stateful is True


def test_env_validation() -> None:
    request = make_request(env={"API_KEY": "abc", "_PRIVATE": "x"})
    assert request.env == {"API_KEY": "abc", "_PRIVATE": "x"}

    for env in [
        {"1BAD": "x"},
        {"BAD-KEY": "x"},
        {"": "x"},
        {"GOOD": ""},
        {"GOOD": "x" * 4097},
        {"GOOD": "bad\x00value"},
        {f"KEY_{i}": "x" for i in range(33)},
    ]:
        with pytest.raises(ValidationError):
            make_request(env=env)


def test_extra_fields_forbidden() -> None:
    with pytest.raises(ValidationError):
        make_request(unexpected="field")


@pytest.mark.parametrize("name", ["a", "hello", "stateful-counter", "a1", "x" * 40])
def test_valid_function_names(name: str) -> None:
    assert validate_function_name(name) == name


@pytest.mark.parametrize(
    "name",
    ["", "Hello", "bad_name", "-leading", "trailing-", "has space", "x" * 41, "a/b", ".."],
)
def test_invalid_function_names(name: str) -> None:
    with pytest.raises(ValueError):
        validate_function_name(name)
