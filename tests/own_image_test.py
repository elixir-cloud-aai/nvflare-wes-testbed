"""Unit tests of `wes/own_image.py`, with a fake Kubernetes API on this host. No other network needed.

The case that matters (#94): Pubgrade-Sidecar rolls out a patch release by
patching the image of the hub's container in its Deployment, and nothing else.
The hub that starts after that rollout must send the sites the image it runs
itself, not the one that `FL_IMAGE` still names.

Usage: python3 tests/own_image_test.py
"""

import ast
import contextlib
import copy
import http.server
import json
import os
import pathlib
import socket
import ssl
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from collections.abc import Iterator
from typing import Any
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

from wes import own_image

REPOSITORY = "docker.io/elixircloud/nvflare-wes-testbed"
OLD = f"{REPOSITORY}:0.2.1"
NEW = f"{REPOSITORY}:0.2.2"
NAMESPACE = "flare"
NAME = "hub-nvflare-wes-hub"
# A decoy: it may only go to the API, never into a message
TOKEN = "decoy-service-account-token"


def deployment(image: str) -> dict[str, Any]:
    """A Deployment as the chart renders it: the hub's container, with `FL_IMAGE` as a fallback for older images.

    `tests/chart.sh` checks the chart's side of these names: that
    `FL_IMAGE_FROM_DEPLOYMENT` names the Deployment, and `FL_IMAGE_CONTAINER`
    the container that the sidecar's patch changes.
    """
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": NAME, "namespace": NAMESPACE},
        "spec": {
            "template": {
                "spec": {
                    "containers": [
                        {
                            "name": "hub",
                            "image": image,
                            "env": [
                                {"name": "FL_IMAGE", "value": image},
                                {"name": "FL_IMAGE_FROM_DEPLOYMENT", "value": NAME},
                                {"name": "FL_IMAGE_CONTAINER", "value": "hub"},
                            ],
                        }
                    ]
                }
            }
        },
    }


def sidecar_patch(stored: dict[str, Any], index: int, image: str) -> None:
    """Apply the JSON patch that Pubgrade-Sidecar sends for a rollout (`_json_patch` in its controllers)."""
    operation = {"op": "replace", "path": f"/spec/template/spec/containers/{index}/image", "value": image}
    *parents, last = operation["path"].strip("/").split("/")
    target: Any = stored
    for key in parents:
        target = target[int(key)] if isinstance(target, list) else target[key]
    target[last] = operation["value"]


class FakeApi:
    """The one route of the Kubernetes API the hub reads, for one Deployment."""

    def __init__(self, stored: dict[str, Any]) -> None:
        self.stored = stored
        self.status = 200
        # Statuses for the next requests, before `status`
        self.statuses: list[int] = []
        self.requests: list[tuple[str, str | None]] = []

    @contextlib.contextmanager
    def serve(self) -> Iterator[str]:
        api = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                api.requests.append((self.path, self.headers.get("Authorization")))
                path = f"/apis/apps/v1/namespaces/{NAMESPACE}/deployments/{NAME}"
                status = api.statuses.pop(0) if api.statuses else api.status
                if status != 200:
                    self._answer(status, {"kind": "Status", "message": f"denied {TOKEN}"})
                elif self.path != path or self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    self._answer(403, {"kind": "Status"})
                else:
                    self._answer(200, api.stored)

            def _answer(self, status: int, body: dict[str, Any]) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args: Any) -> None:
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}"
        finally:
            server.shutdown()
            server.server_close()


def environ(**extra: str) -> dict[str, str]:
    """The hub's environment as the chart sets it, before any rollout."""
    return {"FL_IMAGE": OLD, "FL_IMAGE_FROM_DEPLOYMENT": NAME, "FL_IMAGE_CONTAINER": "hub", **extra}


class AfterRollout(unittest.TestCase):
    """A patch rollout by the sidecar, and the hub that starts after it."""

    def test_new_runs_get_the_hub_release_after_a_patch_rollout(self) -> None:
        api = FakeApi(deployment(OLD))
        with api.serve() as url:

            def read(name: str, container: str) -> str:
                return own_image.image_of(own_image.fetch_deployment(url, NAMESPACE, name, TOKEN), container)

            self.assertEqual(own_image.task_image(environ(), read), OLD)
            sidecar_patch(api.stored, 0, NEW)
            # `FL_IMAGE` keeps the old release: the sidecar patches images only
            self.assertEqual(api.stored["spec"]["template"]["spec"]["containers"][0]["env"][0]["value"], OLD)
            self.assertEqual(own_image.task_image(environ(), read), NEW)
        self.assertEqual(
            api.requests[-1],
            (f"/apis/apps/v1/namespaces/{NAMESPACE}/deployments/{NAME}", f"Bearer {TOKEN}"),
        )

    def test_the_container_by_name_not_by_position(self) -> None:
        stored = deployment(OLD)
        containers = stored["spec"]["template"]["spec"]["containers"]
        containers.insert(0, {"name": "other", "image": "docker.io/library/busybox:1.37"})
        sidecar_patch(stored, 1, NEW)
        self.assertEqual(own_image.image_of(stored, "hub"), NEW)


class Wiring(unittest.TestCase):
    """The WES sends the sites the image of `task_image`, without importing it (that needs FastAPI)."""

    def test_app_takes_the_task_image_from_own_image(self) -> None:
        tree = ast.parse((pathlib.Path(__file__).parent.parent / "wes" / "app.py").read_text())
        assigned = [
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "IMAGE" for t in node.targets)
        ]
        self.assertEqual([ast.unparse(value) for value in assigned], ["own_image.task_image()"])
        # Each task spec of the sites names `IMAGE`, and no other image
        images = [
            ast.unparse(value)
            for node in ast.walk(tree)
            if isinstance(node, ast.Dict)
            for key, value in zip(node.keys, node.values, strict=True)
            if isinstance(key, ast.Constant) and key.value == "image"
        ]
        self.assertTrue(images)
        self.assertEqual(set(images), {"IMAGE"})


class Precedence(unittest.TestCase):
    def test_explicit_image_without_deployment(self) -> None:
        explicit = "registry.example.invalid/fl:1.2.3"
        self.assertEqual(own_image.task_image({"FL_IMAGE": explicit}, self._never), explicit)

    def test_local_default(self) -> None:
        self.assertEqual(own_image.task_image({}, self._never), "nvflare-testbed:local")

    def test_container_defaults_to_hub(self) -> None:
        seen: list[tuple[str, str]] = []

        def read(name: str, container: str) -> str:
            seen.append((name, container))
            return NEW

        self.assertEqual(own_image.task_image({"FL_IMAGE_FROM_DEPLOYMENT": NAME}, read), NEW)
        self.assertEqual(seen, [(NAME, "hub")])

    def test_no_fallback_to_fl_image_when_the_read_fails(self) -> None:
        def read(name: str, container: str) -> str:
            raise own_image.OwnImageError("denied")

        with self.assertRaises(own_image.OwnImageError):
            own_image.task_image(environ(), read)

    @staticmethod
    def _never(name: str, container: str) -> str:
        raise AssertionError("must not read the Deployment")


class Refusals(unittest.TestCase):
    def test_api_error_without_its_body(self) -> None:
        api = FakeApi(deployment(OLD))
        api.status = 403
        with api.serve() as url, self.assertRaises(own_image.OwnImageError) as caught:
            own_image.fetch_deployment(url, NAMESPACE, NAME, TOKEN, sleep=self._no_wait)
        self.assertIn("403", str(caught.exception))
        self.assertNotIn(TOKEN, str(caught.exception))
        # A refusal is final: no second attempt
        self.assertEqual(len(api.requests), 1)

    def test_unreachable_api(self) -> None:
        waits: list[float] = []
        with self.assertRaises(own_image.OwnImageError):
            own_image.fetch_deployment("http://127.0.0.1:9", NAMESPACE, NAME, TOKEN, timeout=2, sleep=waits.append)
        self.assertEqual(waits, [1.0, 2.0])

    def test_retries_a_passing_outage(self) -> None:
        api = FakeApi(deployment(NEW))
        api.statuses = [503, 429]
        waits: list[float] = []
        with api.serve() as url:
            stored = own_image.fetch_deployment(url, NAMESPACE, NAME, TOKEN, sleep=waits.append)
        self.assertEqual(own_image.image_of(stored, "hub"), NEW)
        self.assertEqual(waits, [1.0, 2.0])

    def test_gives_up_after_the_attempts(self) -> None:
        api = FakeApi(deployment(NEW))
        api.status = 503
        with api.serve() as url, self.assertRaises(own_image.OwnImageError) as caught:
            own_image.fetch_deployment(url, NAMESPACE, NAME, TOKEN, attempts=2, sleep=self._no_wait)
        self.assertIn("503", str(caught.exception))
        self.assertEqual(len(api.requests), 2)

    def test_no_proxy(self) -> None:
        api = FakeApi(deployment(NEW))
        proxy = "http://127.0.0.1:9"
        with (
            api.serve() as url,
            mock.patch.dict(os.environ, {"http_proxy": proxy, "HTTP_PROXY": proxy, "no_proxy": "", "NO_PROXY": ""}),
        ):
            stored = own_image.fetch_deployment(url, NAMESPACE, NAME, TOKEN, attempts=1)
        self.assertEqual(own_image.image_of(stored, "hub"), NEW)

    def test_no_redirect(self) -> None:
        elsewhere = FakeApi(deployment(NEW))
        with elsewhere.serve() as target:

            class Redirect(http.server.BaseHTTPRequestHandler):
                def do_GET(self) -> None:
                    self.send_response(307)
                    self.send_header("Location", target + self.path)
                    self.send_header("Content-Length", "0")
                    self.end_headers()

                def log_message(self, *args: Any) -> None:
                    pass

            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                with self.assertRaises(own_image.OwnImageError):
                    own_image.fetch_deployment(
                        f"http://127.0.0.1:{server.server_address[1]}", NAMESPACE, NAME, TOKEN, attempts=1
                    )
            finally:
                server.shutdown()
                server.server_close()
        # The token never reached the other host
        self.assertEqual(elsewhere.requests, [])

    @staticmethod
    def _no_wait(seconds: float) -> None:
        pass

    def test_malformed_answer(self) -> None:
        server = socket.create_server(("127.0.0.1", 0))

        def answer() -> None:
            conn, _ = server.accept()
            with conn:
                conn.recv(65536)
                conn.sendall(b"GARBAGE\r\n\r\n")

        thread = threading.Thread(target=answer, daemon=True)
        thread.start()
        try:
            with self.assertRaises(own_image.OwnImageError):
                own_image.fetch_deployment(
                    f"http://127.0.0.1:{server.getsockname()[1]}", NAMESPACE, NAME, TOKEN, timeout=5, attempts=1
                )
        finally:
            thread.join(5)
            server.close()

    def test_missing_ca_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(own_image.OwnImageError):
            own_image.fetch_deployment("https://127.0.0.1:9", NAMESPACE, NAME, TOKEN, cafile=f"{tmp}/ca.crt")

    def test_https_checks_certificate_and_name(self) -> None:
        handlers: list[Any] = []
        build_opener = urllib.request.build_opener

        def capture(*given: Any) -> Any:
            handlers.extend(given)
            return build_opener(*given)

        with (
            mock.patch.object(own_image.urllib.request, "build_opener", capture),
            self.assertRaises(own_image.OwnImageError),
        ):
            own_image.fetch_deployment("https://127.0.0.1:9", NAMESPACE, NAME, TOKEN, attempts=1)
        contexts = [h._context for h in handlers if isinstance(h, urllib.request.HTTPSHandler)]
        self.assertEqual(len(contexts), 1)
        self.assertEqual(contexts[0].verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(contexts[0].check_hostname)
        proxies = [h.proxies for h in handlers if isinstance(h, urllib.request.ProxyHandler)]
        self.assertEqual(proxies, [{}])

    def test_names_that_are_not_object_names(self) -> None:
        for namespace, name in [("flare", "../secrets/x"), ("flare/../kube-system", NAME), ("", NAME), ("flare", "")]:
            with self.subTest(namespace=namespace, name=name), self.assertRaises(own_image.OwnImageError):
                own_image.fetch_deployment("http://127.0.0.1:9", namespace, name, TOKEN)

    def test_missing_container(self) -> None:
        with self.assertRaises(own_image.OwnImageError):
            own_image.image_of(deployment(OLD), "nope")

    def test_not_a_deployment(self) -> None:
        for body in [{}, {"spec": None}, {"spec": {"template": {"spec": {"containers": "x"}}}}, []]:
            with self.subTest(body=body), self.assertRaises(own_image.OwnImageError):
                own_image.image_of(body, "hub")  # type: ignore[arg-type]

    def test_image_without_tag_or_digest(self) -> None:
        for image in [REPOSITORY, "", "localhost:5000/fl", None]:
            stored = deployment(OLD)
            stored["spec"]["template"]["spec"]["containers"][0]["image"] = image
            with self.subTest(image=image), self.assertRaises(own_image.OwnImageError):
                own_image.image_of(stored, "hub")

    def test_image_with_digest(self) -> None:
        image = f"{REPOSITORY}@sha256:{'0' * 64}"
        stored = copy.deepcopy(deployment(OLD))
        stored["spec"]["template"]["spec"]["containers"][0]["image"] = image
        self.assertEqual(own_image.image_of(stored, "hub"), image)


class InCluster(unittest.TestCase):
    """What the hub takes from its pod: the API's address, its token, namespace and CA."""

    def test_reads_the_service_account(self) -> None:
        calls: list[dict[str, Any]] = []

        def fetch(url: str, namespace: str, name: str, token: str, **kwargs: Any) -> dict[str, Any]:
            calls.append({"url": url, "namespace": namespace, "name": name, "token": token, **kwargs})
            return deployment(NEW)

        with tempfile.TemporaryDirectory() as tmp:
            account = pathlib.Path(tmp)
            (account / "token").write_text(f"{TOKEN}\n")
            (account / "namespace").write_text(NAMESPACE)
            (account / "ca.crt").write_text("not read here")
            env = {"KUBERNETES_SERVICE_HOST": "fd00::1", "KUBERNETES_SERVICE_PORT": "443"}
            image = own_image.read_in_cluster(NAME, "hub", env, account, fetch)
        self.assertEqual(image, NEW)
        self.assertEqual(calls[0]["url"], "https://[fd00::1]:443")
        self.assertEqual((calls[0]["namespace"], calls[0]["name"], calls[0]["token"]), (NAMESPACE, NAME, TOKEN))
        self.assertEqual(calls[0]["cafile"], str(account / "ca.crt"))

    def test_outside_a_pod(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(own_image.OwnImageError):
            own_image.read_in_cluster(NAME, "hub", {}, pathlib.Path(tmp))


if __name__ == "__main__":
    unittest.main()
