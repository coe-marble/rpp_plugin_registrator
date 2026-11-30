"""Compile prepared type interfaces concurrently, then publish on the caller thread."""

from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Lock
from time import monotonic
from typing import Callable

from rpp_common.logger import RppLogger

from . import registry_config as rp
from .plugin_descriptors.core import PluginTypeInfo
from .plugin_registrator.cpp import prepare_cpp_plugin_interface
from .utils import write_json

logger = RppLogger("rpp_plugin_registrator", use_native=True)


@dataclass
class PendingPluginType:
    description: PluginTypeInfo
    publish: Callable[[], None]
    compile_cpp: bool


class TypeRegistrationBatch:
    def __init__(self, registry: dict, jobs: int):
        if isinstance(jobs, bool) or not isinstance(jobs, int) or jobs < 1:
            raise ValueError("Compile jobs must be a positive integer")
        self.registry = registry
        self.jobs = jobs
        self.failed_source = None
        self._types = []
        self._identities = set()

    def add(self, description: PluginTypeInfo, publish: Callable[[], None], *, compile_cpp: bool):
        identity = (description.info["Library"], description.info["ClassName"])
        if identity in self._identities:
            raise ValueError(f"Duplicate plugin type {identity[0]}::{identity[1]} in this refresh")
        self._identities.add(identity)
        self._types.append(PendingPluginType(description, publish, compile_cpp))

    def finish(self) -> None:
        if not self._types:
            return
        futures, prepared = {}, {}
        stopping = Event()
        failure_lock = Lock()
        first_failure = None
        cpp_count = sum(pending.compile_cpp for pending in self._types)
        if cpp_count:
            logger.info("Compiling %d C++ plugin type interfaces; compilation workers: %d",
                        cpp_count, min(self.jobs, cpp_count))

        def build(index, pending):
            nonlocal first_failure
            if stopping.is_set():
                raise CancelledError()
            name = pending.description.info["PluginTypeName"]
            logger.info("Building plugin type %s (%s)", name, pending.description.build_type)
            started = monotonic()
            try:
                result = prepare_cpp_plugin_interface(pending.description)
            except BaseException as error:
                # Signal in the worker before it can pick up another queued job.
                with failure_lock:
                    if first_failure is None:
                        first_failure = (index, error)
                    stopping.set()
                raise
            logger.info("Built plugin type %s in %.2fs", name, monotonic() - started)
            return result

        # Parsing, schema generation and __init__.py edits have all finished.
        pool = ThreadPoolExecutor(max_workers=min(self.jobs, max(1, cpp_count)),
                                  thread_name_prefix="rpp-types")
        try:
            try:
                for index, pending in enumerate(self._types):
                    if stopping.is_set():
                        break
                    if pending.compile_cpp:
                        futures[pool.submit(build, index, pending)] = index
                for future in as_completed(futures):
                    index = futures[future]
                    try:
                        prepared[index] = future.result()
                    except BaseException as error:
                        if first_failure is not None:
                            index, error = first_failure
                        self.failed_source = Path(self._types[index].description.info["SourceFile"])
                        raise error
                pool.shutdown(wait=True)
            except BaseException:
                stopping.set()
                pool.shutdown(wait=False, cancel_futures=True)
                pool.shutdown(wait=True)
                raise

            # Shared libraries and registry records become visible serially,
            # only after every compiler has succeeded.
            for index, pending in enumerate(self._types):
                self.failed_source = Path(pending.description.info["SourceFile"])
                if index in prepared:
                    prepared[index].publish()
                pending.publish()
            write_json(rp.get_app_registry_json_path(), self.registry)
            self.failed_source = None
        finally:
            # Include successful workers not yet collected when another failed.
            for future in futures:
                if future.done() and not future.cancelled() and future.exception() is None:
                    future.result().discard()
