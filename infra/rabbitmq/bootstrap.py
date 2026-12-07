"""Import the pipeline vhost and provision its optional service identities."""

import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

VHOST = "pipeline"
API = "http://rabbitmq:15672/api"
HERE = Path(__file__).parent
ROLE_PASSWORDS = {
    "pipeline-dispatcher": "RABBITMQ_PIPELINE_DISPATCHER_PASSWORD",
    "pipeline-fetch": "RABBITMQ_PIPELINE_FETCH_PASSWORD",
    "pipeline-media": "RABBITMQ_PIPELINE_MEDIA_PASSWORD",
    "pipeline-cv": "RABBITMQ_PIPELINE_CV_PASSWORD",
    "pipeline-backend-results": "RABBITMQ_PIPELINE_RESULTS_PASSWORD",
}


class BootstrapError(RuntimeError):
    pass


class ManagementAPI:
    def __init__(self, username: str, password: str):
        authorization = base64.b64encode(f"{username}:{password}".encode()).decode()
        self.headers = {
            "Authorization": f"Basic {authorization}",
            "Content-Type": "application/json",
        }
        self.http = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect()
        )

    def request(self, method: str, path: str, body: dict | None = None):
        request = urllib.request.Request(
            API + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers=self.headers,
            method=method,
        )
        with self.http.open(request, timeout=15) as response:
            data = response.read()
        return json.loads(data) if data else None

    def wait_ready(self) -> None:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                self.request("GET", "/health/checks/ready-to-serve-clients")
                return
            except urllib.error.HTTPError as error:
                if error.code not in (502, 503, 504):
                    raise
            except OSError:
                pass
            time.sleep(1)
        raise BootstrapError("RabbitMQ management API did not become ready")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def verify_resources(api: ManagementAPI, definitions: dict) -> None:
    """RabbitMQ import can preserve an existing, incompatible declaration."""
    for collection, fields in (
        ("exchanges", ("type", "durable", "auto_delete", "internal", "arguments")),
        ("queues", ("durable", "auto_delete", "arguments")),
    ):
        live = {
            item["name"]: item for item in api.request("GET", f"/{collection}/{VHOST}")
        }
        for expected in definitions[collection]:
            name = expected["name"]
            actual = live.get(name, {})
            if any(actual.get(field) != expected[field] for field in fields):
                raise BootstrapError(f"Incompatible existing RabbitMQ resource: {name}")

    exchanges = {item["name"] for item in definitions["exchanges"]}
    bindings = [
        item
        for item in api.request("GET", f"/bindings/{VHOST}")
        if item["source"] in exchanges
    ]
    fields = ("source", "destination", "destination_type", "routing_key", "arguments")
    actual_bindings = {
        json.dumps({field: item[field] for field in fields}, sort_keys=True)
        for item in bindings
    }
    expected_bindings = {
        json.dumps(item, sort_keys=True) for item in definitions["bindings"]
    }
    if actual_bindings != expected_bindings:
        raise BootstrapError("Unexpected bindings on the managed exchanges")

    fields = ("name", "pattern", "apply-to", "priority", "definition")
    current_policies = [
        {field: item[field] for field in fields}
        for item in api.request("GET", f"/policies/{VHOST}")
    ]
    if sorted(current_policies, key=lambda item: item["name"]) != sorted(
        definitions["policies"], key=lambda item: item["name"]
    ):
        raise BootstrapError("Unexpected policies in the pipeline vhost")


def provision_roles(api: ManagementAPI, passwords: dict[str, str]) -> None:
    roles = json.loads((HERE / "roles.json").read_text())
    for username, password in passwords.items():
        if not password:
            continue
        path = urllib.parse.quote(username, safe="")
        role = roles[username]
        api.request("PUT", f"/users/{path}", {"password": password, "tags": []})
        for exchange, keys in role["topics"].items():
            api.request(
                "PUT",
                f"/topic-permissions/{VHOST}/{path}",
                {"exchange": exchange, "write": keys, "read": "^$", "configure": "^$"},
            )
        api.request(
            "PUT",
            f"/permissions/{VHOST}/{path}",
            {"configure": "^$", "read": role["read"], "write": role["write"]},
        )


def main() -> None:
    username = os.environ["RABBITMQ_ADMIN_USER"]
    password = os.environ["RABBITMQ_ADMIN_PASSWORD"]
    roles = {
        name: os.environ.get(variable, "") for name, variable in ROLE_PASSWORDS.items()
    }
    used_passwords = [password, *(value for value in roles.values() if value)]
    if username in ROLE_PASSWORDS or len(set(used_passwords)) != len(used_passwords):
        raise BootstrapError("Use separate credentials for the administrator and roles")

    api = ManagementAPI(username, password)
    api.wait_ready()
    flags = api.request("GET", "/feature-flags")
    if not any(
        flag["name"] == "stream_queue" and flag["state"] == "enabled" for flag in flags
    ):
        raise BootstrapError("RabbitMQ requires the enabled stream_queue feature flag")

    definitions = json.loads((HERE / "definitions.json").read_text())
    api.request("PUT", f"/vhosts/{VHOST}", {})
    api.request("POST", f"/definitions/{VHOST}", definitions)
    verify_resources(api, definitions)
    provision_roles(api, roles)
    print("RabbitMQ pipeline vhost and topology ready", flush=True)


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as exc:
        sys.exit(
            f"RabbitMQ bootstrap failed with HTTP {exc.code}: check broker configuration"
        )
    except (OSError, ValueError, BootstrapError) as exc:
        if isinstance(exc, BootstrapError):
            sys.exit(str(exc))
        sys.exit(f"RabbitMQ bootstrap failed ({type(exc).__name__})")
