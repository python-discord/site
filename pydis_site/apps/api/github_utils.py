"""Utilities for working with the GitHub API."""
import dataclasses
import datetime
import math
import typing

import httpx2
import jwt
from django.core.cache import cache

from pydis_site import settings

MAX_RUN_TIME = datetime.timedelta(minutes=10)
"""The maximum time allowed before an action is declared timed out."""

INSTALLATION_CACHE_TIMEOUT = 45 * 60
"""Cache duration (seconds) for GitHub App installation tokens (valid for 1 hour)."""


class ArtifactProcessingError(Exception):
    """Base exception for other errors related to processing a GitHub artifact."""

    status: int


class UnauthorizedError(ArtifactProcessingError):
    """The application does not have permission to access the requested repo."""

    status = 401


class NotFoundError(ArtifactProcessingError):
    """The requested resource could not be found."""

    status = 404


class ActionFailedError(ArtifactProcessingError):
    """The requested workflow did not conclude successfully."""

    status = 400


class RunTimeoutError(ArtifactProcessingError):
    """The requested workflow run was not ready in time."""

    status = 408


class RunPendingError(ArtifactProcessingError):
    """The requested workflow run is still pending, try again later."""

    status = 202


@dataclasses.dataclass(frozen=True)
class WorkflowRun:
    """
    A workflow run from the GitHub API.

    https://docs.github.com/en/rest/actions/workflow-runs#get-a-workflow-run
    """

    name: str
    head_sha: str
    created_at: str
    status: str
    conclusion: str
    artifacts_url: str

    @classmethod
    def from_raw(cls, data: dict[str, typing.Any]):
        """Create an instance using the raw data from the API, discarding unused fields."""
        return cls(**{
            key.name: data[key.name] for key in dataclasses.fields(cls)
        })


def generate_token() -> str:
    """
    Generate a JWT token to access the GitHub API.

    The token is valid for roughly 10 minutes after generation, before the API starts
    returning 401s.

    Refer to:
    https://docs.github.com/en/developers/apps/building-github-apps/authenticating-with-github-apps#authenticating-as-a-github-app
    """
    now = datetime.datetime.now(tz=datetime.UTC)
    return jwt.encode(
        {
            "iat": math.floor((now - datetime.timedelta(seconds=60)).timestamp()),  # Issued at
            "exp": math.floor((now + datetime.timedelta(minutes=9)).timestamp()),  # Expires at
            "iss": settings.GITHUB_APP_ID,
        },
        settings.GITHUB_APP_KEY,
        algorithm="RS256"
    )


def _installation_cache_key(owner: str) -> str:
    """Return the cache key for a GitHub App installation."""
    return f"github_installation:{owner}"


def authorize(owner: str, repo: str) -> httpx2.Client:
    """
    Get an access token for the requested repository.

    Installation tokens and accessible repository names are cached per owner
    to avoid repeating the GitHub App handshake on every request.
    """
    cache_key = _installation_cache_key(owner)
    cached = cache.get(cache_key)
    if cached is not None:
        token, accessible_repos = cached
        if repo not in accessible_repos:
            raise NotFoundError(
                "Could not find the requested repository. Make sure the application can access it."
            )
        return httpx2.Client(
            base_url=settings.GITHUB_API,
            headers={"Authorization": f"bearer {token}"},
            timeout=10,
        )

    client = httpx2.Client(
        base_url=settings.GITHUB_API,
        headers={"Authorization": f"bearer {generate_token()}"},
        timeout=10,
    )

    try:
        # Get a list of app installations we have access to
        apps = client.get("app/installations")
        apps.raise_for_status()

        for app in apps.json():
            # Look for an installation with the right owner
            if app["account"]["login"] != owner:
                continue

            # Get the repositories of the specified owner
            app_token = client.post(app["access_tokens_url"])
            app_token.raise_for_status()
            token = app_token.json()["token"]
            client.headers["Authorization"] = f"bearer {token}"

            repos = client.get("installation/repositories")
            repos.raise_for_status()

            accessible_repos = {
                accessible_repo["name"] for accessible_repo in repos.json()["repositories"]
            }
            cache.set(cache_key, (token, accessible_repos), timeout=INSTALLATION_CACHE_TIMEOUT)

            if repo in accessible_repos:
                return client
            break

        raise NotFoundError(
            "Could not find the requested repository. Make sure the application can access it."
        )

    except BaseException as e:
        # Close the client if we encountered an unexpected exception
        client.close()
        raise e


def check_run_status(run: WorkflowRun) -> str:
    """Check if the provided run has been completed, otherwise raise an exception."""
    created_at = (
        datetime.datetime
        .strptime(run.created_at, settings.GITHUB_TIMESTAMP_FORMAT)
        .replace(tzinfo=datetime.UTC)
    )
    run_time = datetime.datetime.now(tz=datetime.UTC) - created_at

    if run.status != "completed":
        if run_time <= MAX_RUN_TIME:
            raise RunPendingError(
                f"The requested run is still pending. It was created "
                f"{run_time.seconds // 60}:{run_time.seconds % 60 :>02} minutes ago."
            )
        raise RunTimeoutError("The requested workflow was not ready in time.")

    if run.conclusion != "success":
        # The action failed, or did not run
        raise ActionFailedError(f"The requested workflow ended with: {run.conclusion}")

    # The requested action is ready
    return run.artifacts_url


def _fetch_artifact(
    client: httpx2.Client,
    owner: str,
    repo: str,
    sha: str,
    action_name: str,
    artifact_name: str,
) -> str:
    """Fetch the artifact download URL using an authorized GitHub client."""
    # Get the workflow runs for this repository filtered by commit SHA
    runs = client.get(
        f"/repos/{owner}/{repo}/actions/runs",
        params={"head_sha": sha, "per_page": 100},
    )
    runs.raise_for_status()
    runs = runs.json()

    # Filter the runs for the one associated with the given SHA
    for run in runs["workflow_runs"]:
        run = WorkflowRun.from_raw(run)
        if run.name == action_name and sha == run.head_sha:
            break
    else:
        raise NotFoundError(
            "Could not find a run matching the provided settings in the previous hundred runs."
        )

    # Check the workflow status
    url = check_run_status(run)

    # Filter the artifacts, and return the download URL
    artifacts = client.get(url)
    artifacts.raise_for_status()

    for artifact in artifacts.json()["artifacts"]:
        if artifact["name"] == artifact_name:
            data = client.get(artifact["archive_download_url"])
            if data.status_code == 302:
                return str(data.next_request.url)

            # The following line is left untested since it should in theory be impossible
            data.raise_for_status()  # pragma: no cover

    raise NotFoundError("Could not find an artifact matching the provided name.")


def get_artifact(owner: str, repo: str, sha: str, action_name: str, artifact_name: str) -> str:
    """Get a download URL for a build artifact."""
    client = authorize(owner, repo)
    try:
        return _fetch_artifact(client, owner, repo, sha, action_name, artifact_name)
    except httpx2.HTTPStatusError as e:
        if e.response.status_code != 401:
            raise
        # Cached installation token may have been revoked or expired early; evict and retry once.
        cache.delete(_installation_cache_key(owner))
    finally:
        client.close()

    client = authorize(owner, repo)
    try:
        return _fetch_artifact(client, owner, repo, sha, action_name, artifact_name)
    finally:
        client.close()
