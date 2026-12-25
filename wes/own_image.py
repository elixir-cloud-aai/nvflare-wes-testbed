"""The image of the sites' tasks (`FL_IMAGE`), in step with the hub's own image.

On Kubernetes, the hub reads the image of its own container from its own
Deployment when it starts (`FL_IMAGE_FROM_DEPLOYMENT`, `FL_IMAGE_CONTAINER`).
Pubgrade-Sidecar rolls out a patch release by patching that image, and only
that: an environment value with the image, such as `FL_IMAGE`, would keep the
old release, so the sites would run another release than the hub (#94). The
patch replaces the pod, and the new hub reads the new image.

The read needs a service account that may `get` this one Deployment, nothing
else (see `templates/rbac.yaml` of the chart). If it fails, the hub doesn't
start, rather than send the sites a stale image. Elsewhere, such as in Docker
Compose, `FL_IMAGE` names the image, by default `nvflare-testbed:local`.
"""

import http.client
import json
import os
import pathlib
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any

DEFAULT_IMAGE = "nvflare-testbed:local"
DEFAULT_CONTAINER = "hub"
# Where Kubernetes mounts the token, namespace and CA of a pod's service account
SERVICE_ACCOUNT = pathlib.Path("/var/run/secrets/kubernetes.io/serviceaccount")
# Names of namespaces and Deployments (RFC 1123 labels and subdomains), so that
# no name can lead the request elsewhere in the API
_OBJECT_NAME = re.compile(r"[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?")
# A tag (after the last `/`) or a digest. The chart's schema refuses moving tags
_PINNED = re.compile(r"(@sha256:[0-9a-f]{64}|:[\w][\w.-]{0,127})$")


class OwnImageError(RuntimeError):
    """The hub's own image can't be read. The message holds no token."""


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """Refuses redirects, which would take the token along, maybe to another host."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def task_image(
    environ: Mapping[str, str] | None = None,
    read: Callable[[str, str], str] | None = None,
) -> str:
    """The image of the sites' tasks.

    Args:
        environ: The environment, by default the process's.
        read: Reads the image of a container (second argument) of a
            Deployment (first argument), by default from the Kubernetes API
            with the pod's service account (`read_in_cluster`).

    Returns:
        With `FL_IMAGE_FROM_DEPLOYMENT`, the image of the container named
        `FL_IMAGE_CONTAINER` (default `hub`) of that Deployment, whatever
        `FL_IMAGE` says; otherwise `FL_IMAGE`, or `nvflare-testbed:local`.

    Raises:
        OwnImageError: The Deployment can't be read, or has no such container
            with a tag or digest. No fallback to `FL_IMAGE`: it may be stale.
    """
    environ = os.environ if environ is None else environ
    deployment = environ.get("FL_IMAGE_FROM_DEPLOYMENT", "").strip()
    if not deployment:
        return environ.get("FL_IMAGE", "").strip() or DEFAULT_IMAGE
    container = environ.get("FL_IMAGE_CONTAINER", "").strip() or DEFAULT_CONTAINER
    if read is not None:
        return read(deployment, container)
    return read_in_cluster(deployment, container, environ)


def read_in_cluster(
    deployment: str,
    container: str,
    environ: Mapping[str, str],
    account: pathlib.Path = SERVICE_ACCOUNT,
    fetch: Callable[..., Any] | None = None,
) -> str:
    """Read the image of a container of a Deployment in the pod's namespace, as the pod's service account.

    Args:
        deployment: Name of the Deployment.
        container: Name of the container.
        environ: The environment, with the API's address
            (`KUBERNETES_SERVICE_HOST`, `KUBERNETES_SERVICE_PORT`).
        account: The directory of the service account's token, namespace and CA.
        fetch: Reads a Deployment, by default `fetch_deployment`.

    Returns:
        The container's image.

    Raises:
        OwnImageError: Not in a pod with a service account token, or the read
            fails (see `fetch_deployment` and `image_of`).
    """
    host = environ.get("KUBERNETES_SERVICE_HOST", "").strip()
    port = environ.get("KUBERNETES_SERVICE_PORT", "").strip() or "443"
    if not host:
        raise OwnImageError("FL_IMAGE_FROM_DEPLOYMENT needs a pod: KUBERNETES_SERVICE_HOST is not set")
    try:
        token = (account / "token").read_text().strip()
        namespace = (account / "namespace").read_text().strip()
    except OSError as exc:
        raise OwnImageError(
            f"FL_IMAGE_FROM_DEPLOYMENT needs the pod's service account token in {account}: {exc.strerror}"
        ) from None
    if ":" in host:
        host = f"[{host}]"
    fetch = fetch_deployment if fetch is None else fetch
    stored = fetch(f"https://{host}:{port}", namespace, deployment, token, cafile=str(account / "ca.crt"))
    return image_of(stored, container)


def fetch_deployment(
    api_url: str,
    namespace: str,
    name: str,
    token: str,
    cafile: str | None = None,
    timeout: float = 10,
    attempts: int = 3,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Get a Deployment from the Kubernetes API, directly, never through a proxy.

    Args:
        api_url: The API's base URL, without a trailing `/`.
        namespace: The Deployment's namespace.
        name: The Deployment's name.
        token: The bearer token.
        cafile: The CA bundle to check the API's certificate with, by default
            the system's.
        timeout: Seconds to wait for the API, per attempt.
        attempts: Attempts in all, for answers that may pass (no answer, a
            malformed one, 429 or 5xx), 1, 2, 4 … seconds apart. Other
            refusals, such as 403, end at once.
        sleep: Waits between attempts.

    Returns:
        The Deployment.

    Raises:
        OwnImageError: A name isn't an object name, the CA bundle can't be
            read, or the API can't be reached, refuses or answers with no JSON
            object. The message holds the status, never the token or the answer.
    """
    for what, value in (("namespace", namespace), ("Deployment name", name)):
        if not _OBJECT_NAME.fullmatch(value):
            raise OwnImageError(f"Not a valid {what}: {value!r}")
    url = f"{api_url}/apis/apps/v1/namespaces/{namespace}/deployments/{name}"
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
    # No proxy: `HTTPS_PROXY` of the pod is for the outside, not the cluster's API
    # No redirects: the token would go along
    handlers: list[urllib.request.BaseHandler] = [urllib.request.ProxyHandler({}), _NoRedirects()]
    try:
        if urllib.parse.urlsplit(url).scheme == "https":
            # Checks the API's certificate against `cafile`, and its name
            handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=cafile)))
    except OSError as exc:
        raise OwnImageError(f"Can't read the CA bundle {cafile}: {type(exc).__name__}") from None
    opener = urllib.request.build_opener(*handlers)
    for attempt in range(1, max(attempts, 1) + 1):
        try:
            with opener.open(request, timeout=timeout) as response:
                body = json.load(response)
            break
        except urllib.error.HTTPError as exc:
            if not (exc.code == 429 or exc.code >= 500) or attempt >= attempts:
                raise OwnImageError(
                    f"The Kubernetes API answered {exc.code} to reading Deployment {namespace}/{name}:"
                    " the service account may lack `get` on it"
                ) from None
        except (OSError, ValueError, http.client.HTTPException) as exc:
            if attempt >= attempts:
                raise OwnImageError(f"Can't read Deployment {namespace}/{name}: {type(exc).__name__}") from None
        sleep(2.0 ** (attempt - 1))
    if not isinstance(body, dict):
        raise OwnImageError(f"Deployment {namespace}/{name} is not a JSON object")
    return body


def image_of(deployment: Mapping[str, Any], container: str) -> str:
    """The image of a container of a Deployment's pod template.

    Args:
        deployment: The Deployment.
        container: Name of the container.

    Returns:
        The container's image.

    Raises:
        OwnImageError: There is no such container, or its image has neither a
            tag nor a digest.
    """
    try:
        containers = deployment["spec"]["template"]["spec"]["containers"]
        if not isinstance(containers, list):
            raise TypeError
        image = next(c.get("image") for c in containers if isinstance(c, dict) and c.get("name") == container)
    except (KeyError, TypeError, StopIteration):
        raise OwnImageError(f"The Deployment has no container {container!r}") from None
    if not (isinstance(image, str) and _PINNED.search(image.rsplit("/", 1)[-1])):
        raise OwnImageError(f"The image of container {container!r} has neither a tag nor a digest: {image!r}")
    return image
