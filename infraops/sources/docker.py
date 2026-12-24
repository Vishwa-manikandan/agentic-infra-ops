"""The only code in the project that changes anything outside its own database.

It can do one thing: restart a container the owner has allowed. There is no shell and no
command text, so nothing the model writes can be executed.
"""

import httpx

from . import SourceError

COMPOSE_SERVICE_LABEL = "com.docker.compose.service"


class Docker:
    def __init__(self, host: str, transport: httpx.BaseTransport | None = None):
        self.host = host
        base_url = "http://docker"
        if host.startswith("unix://") and transport is None:
            transport = httpx.HTTPTransport(uds=host.removeprefix("unix://"))
        elif host.startswith("tcp://"):
            base_url = "http://" + host.removeprefix("tcp://")
        self._http = httpx.Client(base_url=base_url, timeout=60, transport=transport)

    @property
    def enabled(self) -> bool:
        return bool(self.host)

    def _call(self, method: str, path: str, params: dict | None = None) -> httpx.Response:
        if not self.enabled:
            raise SourceError("Docker isn't connected, so actions are turned off.")
        try:
            response = self._http.request(method, path, params=params)
        except httpx.HTTPError as error:
            raise SourceError(f"Docker can't be reached at {self.host}.") from error
        if response.status_code >= 400:
            reason = response.text.strip()[:200]
            raise SourceError(f"Docker refused the request ({response.status_code}): {reason}")
        return response

    def containers(self) -> list[dict]:
        """Containers as {id, name, state}. The name is the Compose service when there is one."""
        found = []
        for item in self._call("GET", "/containers/json", {"all": "true"}).json():
            plain_name = item["Names"][0].lstrip("/") if item["Names"] else item["Id"][:12]
            found.append(
                {
                    "id": item["Id"],
                    "name": item.get("Labels", {}).get(COMPOSE_SERVICE_LABEL) or plain_name,
                    "container_name": plain_name,
                    "state": item["State"],
                }
            )
        return found

    def restart(self, name: str) -> str:
        """Restart exactly one container and return its name."""
        matches = [c for c in self.containers() if name in (c["name"], c["container_name"])]
        if not matches:
            raise SourceError(f"No container named {name} was found.")
        if len(matches) > 1:
            raise SourceError(f"{len(matches)} containers match {name}, so none was restarted.")
        self._call("POST", f"/containers/{matches[0]['id']}/restart", {"t": 10})
        return matches[0]["container_name"]

    def check(self) -> None:
        self.containers()
