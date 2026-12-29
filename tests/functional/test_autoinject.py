import pytest

from pydio.api import Injector, Provider


def test_listener_starts_on_entry_and_stops_on_exit():
    provider = Provider()
    events = []

    @provider.provides("listener", autoinject=True)
    def listener():
        events.append("start")
        try:
            yield
        finally:
            events.append("stop")

    @provider.provides("lazy")
    def lazy():
        pytest.fail("ordinary factories should remain lazy")

    injector = Injector(provider)
    assert events == []
    with injector:
        assert events == ["start"]
        assert injector.inject("listener") is None
    assert events == ["start", "stop"]


def test_attached_factories_follow_scope_and_environment_overrides():
    provider = Provider()
    other = Provider()
    events = []

    @other.provides("listener", scope="request", autoinject=True)
    def listener(injector):
        events.append(injector.inject("config"))

    other.register_instance("listener", None, scope="request", env="disabled")
    provider.register_instance("config", "start")
    provider.attach(other)
    with Injector(provider) as root:
        with root.scoped("request", env="disabled"):
            assert events == []
        for count in (1, 2):
            with root.scoped("request", env="testing"):
                assert events == ["start"] * count


def test_failed_entry_closes_started_factories():
    provider = Provider()
    events = []

    @provider.provides("listener", autoinject=True)
    def listener():
        try:
            yield
        finally:
            events.append("stop")

    @provider.provides("broken", autoinject=True)
    def broken():
        raise ValueError("startup failed")

    injector = Injector(provider)
    with pytest.raises(ValueError, match="startup failed"):
        with injector:
            pytest.fail("scope entry should fail")
    assert events == ["stop"]
    assert injector.is_closed()


@pytest.mark.asyncio
async def test_async_entry_awaits_factories_and_reuses_instances():
    provider = Provider()
    events = []
    provider.register_func("sync", lambda: events.append("sync"), autoinject=True)

    @provider.provides("listener", autoinject=True)
    async def listener():
        events.append("start")
        yield 123
        events.append("stop")

    async with Injector(provider) as injector:
        assert events == ["sync", "start"]
        assert await injector.inject("listener") == 123
    assert events == ["sync", "start", "stop"]


@pytest.mark.asyncio
async def test_failed_async_entry_closes_started_factories():
    provider = Provider()
    events = []

    @provider.provides("listener", autoinject=True)
    async def listener():
        try:
            yield
        finally:
            events.append("stop")

    @provider.provides("broken", autoinject=True)
    async def broken():
        raise ValueError("startup failed")

    injector = Injector(provider)
    with pytest.raises(ValueError, match="startup failed"):
        async with injector:
            pytest.fail("scope entry should fail")
    assert events == ["stop"]
    assert injector.is_closed()


def test_only_matching_async_factories_require_async_entry():
    provider = Provider()

    @provider.provides("listener", scope="request", autoinject=True)
    async def listener():
        pytest.fail("cannot run this coroutine in a synchronous scope")

    with Injector(provider) as root:
        request = root.scoped("request")
        with pytest.raises(TypeError, match="async with"):
            with request:
                pytest.fail("scope entry should fail")
        assert request.is_closed()
    assert root.is_closed()
