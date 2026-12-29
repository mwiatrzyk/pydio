# ---------------------------------------------------------------------------
# pydio/injector.py
#
# Copyright (C) 2021 - 2025 Maciej Wiatrzyk <maciej.wiatrzyk@gmail.com>
#
# This file is part of PyDIO library and is released under the terms of the
# MIT license: http://opensource.org/licenses/mit-license.php.
#
# See LICENSE.txt for details.
# ---------------------------------------------------------------------------
import asyncio
import inspect
import sys
import threading
import typing
import weakref
from typing import Awaitable, Hashable, Optional

from . import exc
from .base import IFactory, IInjector, IUnboundFactoryRegistry


class Injector(IInjector):
    """Dependency injector main class.

    :param provider:
        Unbound factory provider to work on

    :param env:
        Name of the environment this injector will use when making queries to
        :class:`IUnboundFactoryRegistry` object given via **provider**.

        This can be obtained f.e. from environment variable. Once injector is
        created you will not be able to change this.

        See :meth:`IUnboundFactoryRegistry.get` for more details.
    """

    def __init__(self, provider: IUnboundFactoryRegistry, env: Hashable = None):
        self._provider = provider
        self._env = env
        self._cache: typing.Dict[typing.Any, IFactory] = {}
        self._lock = threading.RLock()
        self._scope = None
        self._child_injectors: typing.List[Injector] = []
        self.__parent = None

    def _autoinjections(self):
        # Custom factory registries only have to implement get() and has_awaitables().
        get_autoinjections = getattr(self._provider, "_get_autoinjections", None)
        return get_autoinjections(self._scope, self._env) if get_autoinjections is not None else ()

    def __enter__(self):
        try:
            for key, is_async in self._autoinjections():
                if is_async:
                    raise TypeError(f"Use 'async with' to autoinject {key!r}")
                self.inject(key)
        except BaseException:
            self.__exit__(*sys.exc_info())
            raise
        return self

    async def __aenter__(self):
        try:
            for key, is_async in self._autoinjections():
                instance = self.inject(key)
                if is_async:
                    await instance
        except BaseException:
            await self.__aexit__(*sys.exc_info())
            raise
        return self

    def __exit__(self, exc_type, exc, tb):
        self._do_close(exc_type, exc, tb, synchronous=True)

    async def __aexit__(self, exc_type, exc, tb):
        if exc_type is None:
            maybe_coroutine = self.close()
        else:
            maybe_coroutine = self._do_close(exc_type, exc, tb)
        if inspect.iscoroutine(maybe_coroutine):
            await maybe_coroutine

    @property
    def _parent(self):
        if self.__parent is not None:
            return self.__parent()
        return None

    @_parent.setter
    def _parent(self, value):
        self.__parent = weakref.ref(value)

    @property
    def env(self) -> Optional[Hashable]:
        """Environment assigned to this injector."""
        return self._env

    def inject(self, key):
        """See :class:`IInjector.inject`."""
        if key in self._cache:
            return self._cache[key].get_instance()
        with self._lock:
            if self.is_closed():
                raise self.AlreadyClosedError()
            if key in self._cache:
                return self._cache[key].get_instance()
            unbound_instance = self._provider.get(key, self._env)
            if unbound_instance is None:
                raise self.NoProviderFoundError(key=key, env=self._env)
            if unbound_instance.scope != self._scope:
                if self._parent is not None:
                    return self._parent.inject(key)
                raise self.OutOfScopeError(
                    key=key,
                    scope=self._scope,
                    required_scope=unbound_instance.scope,
                )
            instance = unbound_instance.bind(self)
            self._cache[key] = instance
            return instance.get_instance()

    def scoped(self, scope: Hashable, env: Hashable = None) -> IInjector:
        """See :meth:`pydio.base.IInjector.scoped`."""
        if env is not None:
            parent_env = self._env
            if parent_env is not None and parent_env != env:
                raise ValueError(
                    "scoped() got an invalid value for parameter 'env': expected {!r} or None, got {!r}".format(
                        parent_env, env
                    )
                )
        with self._lock:
            injector = self.__class__(self._provider, env=env or self._env)
            self._child_injectors.append(injector)
            injector._parent = self  # pylint: disable=protected-access
            injector._scope = scope  # type: ignore
            return injector

    def close(self) -> Optional[Awaitable[None]]:
        """See :meth:`pydio.base.IInjector.close`."""
        return self._do_close()

    def _do_close(self, exc_type=None, exc=None, tb=None, *, synchronous=False) -> Optional[Awaitable[None]]:
        if self._provider is not None:
            with self._lock:
                provider = self._provider
                awaitables = []
                for child in list(self._child_injectors):
                    maybe_awaitable = child._do_close(exc_type, exc, tb, synchronous=synchronous)
                    if maybe_awaitable is not None:
                        awaitables.append(maybe_awaitable)
                first_exc_raised = None
                for instance in self._cache.values():
                    try:
                        maybe_awaitable = instance.close(exc_type, exc, tb)
                        if maybe_awaitable is not None:
                            awaitables.append(maybe_awaitable)
                    except Exception as e:
                        if first_exc_raised is None:
                            first_exc_raised = e
                # An async registration in a different scope should not make
                # an otherwise synchronous context return an unawaited close.
                if awaitables or (not synchronous and provider.has_awaitables()):

                    async def do_async_close(awaitables):
                        self._provider = None
                        self._detach_from_parent()
                        await asyncio.gather(*awaitables)
                        if first_exc_raised is not None:
                            raise first_exc_raised

                    return do_async_close(awaitables)
                self._provider = None  # type: ignore
            self._detach_from_parent()
            if first_exc_raised is not None:
                raise first_exc_raised
        return None

    def _detach_from_parent(self):
        # Called without holding own lock, so that closing a child and its
        # parent concurrently from two threads cannot deadlock.
        parent = self._parent
        if parent is not None:
            with parent._lock:  # pylint: disable=protected-access
                if self in parent._child_injectors:  # pylint: disable=protected-access
                    parent._child_injectors.remove(self)  # pylint: disable=protected-access

    def is_closed(self) -> bool:
        """Return True if this injector was closed or False otherwise."""
        return self._provider is None

    class NoProviderFoundError(exc.InjectorError):
        """Raised when there was no matching provider found for given key.

        :param key:
            Searched key

        :param env:
            Searched environment
        """

        message_template = "No provider found for: key={self.key!r}, env={self.env!r}"

        def __init__(self, key, env):
            super().__init__(key=key, env=env)

        @property
        def key(self) -> Hashable:
            return self.params["key"]

        @property
        def env(self) -> Hashable:
            return self.params["env"]

    class OutOfScopeError(exc.InjectorError):
        """Raised when there was attempt to create object that was registered
        for different scope.

        :param key:
            Searched key

        :param scope:
            Injector's own scope

        :param required_scope:
            Required scope
        """

        message_template = (
            "Cannot inject {self.key!r} due to scope mismatch: "
            "{self.required_scope!r} (required) != {self.scope!r} (owned)"
        )

        def __init__(self, key, scope, required_scope):
            super().__init__(key=key, scope=scope, required_scope=required_scope)

        @property
        def key(self) -> Hashable:
            return self.params["key"]

        @property
        def scope(self) -> Hashable:
            return self.params["scope"]

        @property
        def required_scope(self) -> Hashable:
            return self.params["required_scope"]

    class AlreadyClosedError(exc.InjectorError):
        """Raised when operation on a closed injector was performed."""

        message_template = "This injector was already closed"
