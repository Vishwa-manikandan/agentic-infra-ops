"""The only code in the project that changes anything outside its own database.

It can do one thing: restart a container the owner has allowed. There is no shell and no
command text, so nothing the model writes can be executed.
"""

from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

from . import SourceError

COMPOSE_SERVICE_LABEL = "com.docker.compose.service"
LOOP_RESTARTS = 3
LOOP_UPTIME_SECONDS = 120


@dataclass(frozen=True)
class ContainerState:
    name: str
    status: str  # Docker's word: running, exited, restarting, paused, dead or created
    exit_code: int = 0
    out_of_memory: bool = False
    restarts: int = 0
    uptime_seconds: float = 0
    starts_itself: bool = False  # Docker starts it again after a crash

    @property
    def stopped(self) -> bool:
        return self.status in ("exited", "dead", "created")

    @property
    def looping(self) -> bool:
        """Docker keeps starting it and it keeps stopping. It is briefly "running" in between."""
        return self.status == "restarting" or (
            self.status == "running"
            and self.restarts >= LOOP_RESTARTS
            and self.uptime_seconds < LOOP_UPTIME_SECONDS
        )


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

    def _find(self, name: str) -> dict:
        """The one container with this name. More than one match is an error, never a guess."""
        matches = [c for c in self.containers() if name in (c["name"], c["container_name"])]
        if not matches:
            raise SourceError(f"No container named {name} was found.")
        if len(matches) > 1:
            raise SourceError(f"{len(matches)} containers match {name}, so none was chosen.")
        return matches[0]

    def state(self, name: str) -> ContainerState:
        found = self._find(name)
        details = self._call("GET", f"/containers/{found['id']}/json").json()
        state = details["State"]
        policy = details.get("HostConfig", {}).get("RestartPolicy", {}).get("Name", "")
        started = datetime.fromisoformat(state["StartedAt"])
        return ContainerState(
            name=found["container_name"],
            status=state["Status"],
            exit_code=state.get("ExitCode", 0),
            out_of_memory=bool(state.get("OOMKilled")),
            restarts=details.get("RestartCount", 0),
            uptime_seconds=(datetime.now(UTC) - started).total_seconds(),
            starts_itself=policy in ("always", "unless-stopped", "on-failure"),
        )

    def restart(self, name: str) -> str:
        """Restart exactly one container, or start it if it has stopped. Returns its name."""
        found = self._find(name)
        self._call("POST", f"/containers/{found['id']}/restart", {"t": 10})
        return found["container_name"]

    def check(self) -> None:
        self.containers()
