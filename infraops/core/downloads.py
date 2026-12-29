"""Gets the language models the app needs, so nobody has to type an Ollama command."""

import logging
import threading
import time
from collections.abc import Callable

from ..sources.ollama import ModelError, Ollama, Progress

logger = logging.getLogger("infraops.models")

RETRY_SECONDS = 300


def plain_name(model: str) -> str:
    return model.removesuffix(":latest")


class ModelDownloads:
    """At most one download at a time. `ended` is called after each one, good or bad."""

    def __init__(self, ollama: Ollama, ended: Callable[[], None]):
        self._ollama, self._ended = ollama, ended
        self._lock = threading.Lock()
        self._retry_at = 0.0
        self._failed: tuple[str, ...] = ()
        self.active = ""  # the model being downloaded
        self.progress: Progress | None = None
        self.problem = ""

    def ensure(self, models: list[str]) -> bool:
        """Start downloading the first missing model. True when the main model is there."""
        try:
            installed = self._ollama.models()
        except ModelError:
            return False  # Ollama itself is away, which the connection list reports
        missing = tuple(m for m in models if plain_name(m) not in installed)
        ready = models[0] not in missing
        with self._lock:
            if ready:
                self.problem = ""
            if not missing or self.active:
                return ready
            # A different model may work where the last one didn't, so it is tried at once.
            if missing == self._failed and time.monotonic() < self._retry_at:
                return ready
            self.active, self.progress, self.problem = missing[0], None, ""
        threading.Thread(target=self._download, args=(missing,), daemon=True).start()
        return ready

    def _download(self, missing: tuple[str, ...]) -> None:
        model, problem = missing[0], ""
        logger.info("Downloading the model %s", model)
        try:
            for progress in self._ollama.pull(model):
                self.progress = progress
            logger.info("The model %s is ready", model)
        except ModelError as error:
            problem = str(error)
            logger.warning(problem)
        with self._lock:
            self._failed = missing if problem else ()
            self._retry_at = time.monotonic() + RETRY_SECONDS
            self.active, self.progress, self.problem = "", None, problem
        self._ended()

    @property
    def percent(self) -> int:
        progress = self.progress
        return int(100 * progress.done / progress.total) if progress and progress.total else 0
