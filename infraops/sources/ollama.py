"""Local language model client. Every reply is validated before anything uses it."""

import json
import threading
from collections.abc import Iterator
from dataclasses import dataclass

import httpx
from pydantic import BaseModel, ValidationError

from . import SourceError


class ModelError(SourceError):
    """The model is unreachable, missing, or did not give a usable reply."""


class ModelMissing(ModelError):
    """The model has not been downloaded."""


@dataclass(frozen=True)
class Progress:
    done: int  # bytes
    total: int


class Ollama:
    def __init__(self, base_url: str, timeout: float, transport: httpx.BaseTransport | None = None):
        self.base_url = base_url
        self._http = httpx.Client(
            base_url=base_url, timeout=httpx.Timeout(timeout, connect=5), transport=transport
        )
        # A local model answers one request at a time; queueing here keeps timeouts honest.
        self._busy = threading.Lock()

    def structured[T: BaseModel](self, model: str, system: str, prompt: str, schema: type[T]) -> T:
        """Ask for a reply matching the schema. One retry, then a ModelError."""
        messages = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
        problem = ""
        for _ in range(2):
            text = self._chat(model, messages, schema.model_json_schema())
            try:
                return schema.model_validate_json(text)
            except ValidationError as error:
                problem = str(error)
                messages += [
                    {"role": "assistant", "content": text[:2000]},
                    {"role": "user", "content": f"That was not valid. Fix it: {problem[:500]}"},
                ]
        raise ModelError(f"The model {model} did not give a usable answer.")

    def _chat(self, model: str, messages: list[dict], schema: dict) -> str:
        body = {
            "model": model,
            "messages": messages,
            "stream": False,
            "format": schema,
            "options": {"temperature": 0, "num_predict": 700, "num_ctx": 8192},
        }
        try:
            with self._busy:
                response = self._http.post("/api/chat", json=body)
        except httpx.TimeoutException as error:
            raise ModelError(f"The model {model} took too long to answer.") from error
        except httpx.HTTPError as error:
            raise ModelError(f"The model can't be reached at {self.base_url}.") from error
        self._raise_for_status(response, model)
        return response.json()["message"]["content"]

    def stream(self, model: str, system: str, prompt: str) -> Iterator[str]:
        body = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            "options": {"temperature": 0.2, "num_predict": 400, "num_ctx": 8192},
        }
        try:
            with self._busy, self._http.stream("POST", "/api/chat", json=body) as response:
                if response.status_code >= 400:
                    response.read()
                self._raise_for_status(response, model)
                for line in response.iter_lines():
                    if line:
                        yield json.loads(line).get("message", {}).get("content", "")
        except httpx.TimeoutException as error:
            raise ModelError(f"The model {model} took too long to answer.") from error
        except httpx.HTTPError as error:
            raise ModelError(f"The model can't be reached at {self.base_url}.") from error

    def embed(self, model: str, text: str) -> list[float]:
        try:
            response = self._http.post("/api/embed", json={"model": model, "input": text})
        except httpx.HTTPError as error:
            raise ModelError(f"The model can't be reached at {self.base_url}.") from error
        self._raise_for_status(response, model)
        return response.json()["embeddings"][0]

    def models(self) -> list[str]:
        try:
            response = self._http.get("/api/tags", timeout=5)
            response.raise_for_status()
        except httpx.HTTPError as error:
            raise ModelError(f"The model can't be reached at {self.base_url}.") from error
        return sorted(m["name"].removesuffix(":latest") for m in response.json()["models"])

    def pull(self, model: str) -> Iterator[Progress]:
        """Download a model. Ollama continues a download that was cut off earlier."""
        layers: dict[str, Progress] = {}
        try:
            with self._http.stream(
                "POST", "/api/pull", json={"model": model}, timeout=httpx.Timeout(300, connect=5)
            ) as response:
                if response.status_code >= 400:
                    response.read()
                    self._raise_for_status(response, model)
                for line in response.iter_lines():
                    if not line:
                        continue
                    update = json.loads(line)
                    if "error" in update:
                        raise ModelError(
                            f"The model {model} couldn't be downloaded: {update['error'][:200]}"
                        )
                    if update.get("total"):
                        layers[update.get("digest", "")] = Progress(
                            update.get("completed", 0), update["total"]
                        )
                        yield Progress(
                            sum(p.done for p in layers.values()),
                            sum(p.total for p in layers.values()),
                        )
        except httpx.HTTPError as error:
            raise ModelError(f"The download of {model} was interrupted.") from error

    @staticmethod
    def _raise_for_status(response: httpx.Response, model: str) -> None:
        if response.status_code == 404:
            raise ModelMissing(f"The model {model} isn't installed yet.")
        if response.status_code >= 400:
            raise ModelError(f"The model server returned an error ({response.status_code}).")
