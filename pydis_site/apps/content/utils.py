import datetime
import functools
import json
import logging
import tarfile
import threading
from http import HTTPStatus
from io import BytesIO
from pathlib import Path

import frontmatter
import httpx2
import markdown
import yaml
from django.db import close_old_connections, connection, transaction
from django.http import Http404
from django.utils import timezone
from markdown.extensions.toc import TocExtension

from pydis_site import settings
from .models import Commit, Tag

TAG_CACHE_TTL = datetime.timedelta(hours=1)
log = logging.getLogger(__name__)
_tag_refresh_lock = threading.Lock()


class TagUpdateError(Exception):
    """Raised when tags cannot be fetched from GitHub and no cached data is available."""


def github_client(**kwargs) -> httpx2.Client:
    """Get a client to access the GitHub API with important settings pre-configured."""
    client = httpx2.Client(
        base_url=settings.GITHUB_API,
        follow_redirects=True,
        timeout=settings.TIMEOUT_PERIOD,
        **kwargs
    )
    if settings.GITHUB_TOKEN:  # pragma: no cover
        if not client.headers.get("Authorization"):
            client.headers = {"Authorization": f"token {settings.GITHUB_TOKEN}"}

    return client


def get_category(path: Path) -> dict[str, str]:
    """Load category information by name from _info.yml."""
    if not path.is_dir():
        raise Http404("Category not found.")

    return yaml.safe_load(path.joinpath("_info.yml").read_text(encoding="utf-8"))


def get_categories(path: Path) -> dict[str, dict]:
    """Get information for all categories."""
    categories = {}

    for item in path.iterdir():
        if item.is_dir():
            categories[item.name] = get_category(item)

    return categories


@functools.cache
def get_tags_static() -> list[Tag]:
    """
    Fetch tag information in static builds.

    This also includes some fake tags to preview the tag groups feature.
    This will return a cached value, so it should only be used for static builds.
    """
    tags = fetch_tags()
    for tag in tags[3:5]:  # pragma: no cover
        tag.group = "very-cool-group"
    return tags


def fetch_tags() -> list[Tag]:
    """
    Fetch tag data from the GitHub API.

    The entire repository is downloaded and extracted locally because
    getting file content would require one request per file, and can get rate-limited.
    """
    with github_client() as client:
        # Grab metadata
        metadata = client.get("/repos/python-discord/bot/contents/bot/resources/tags")
        metadata.raise_for_status()

        hashes = {}
        for entry in metadata.json():
            if entry["type"] == "dir":
                # Tag group
                dir_response = client.get(entry["url"])
                dir_response.raise_for_status()
                files = dir_response.json()
            else:
                files = [entry]

            for file in files:
                hashes[file["name"]] = file["sha"]

        # Download the files
        tar_file = client.get("/repos/python-discord/bot/tarball")
        tar_file.raise_for_status()

    tags = []
    with tarfile.open(fileobj=BytesIO(tar_file.content)) as repo:
        for file in repo.getmembers():
            if "/bot/resources/tags" not in file.path or not file.path.endswith(".md"):
                continue

            name = Path(file.path).name
            parent = Path(file.path).parent.name
            group = None
            if parent != "tags":
                # Tags in sub-folders are considered part of a group
                group = parent

            f = repo.extractfile(file)
            if f is None:
                continue
            body = f.read().decode("utf-8")
            tags.append(Tag(
                name=name.removesuffix(".md"),
                sha=hashes[name],
                group=group,
                body=body,
                last_commit=None,
            ))

    return tags


def set_tag_commit(tag: Tag) -> None:
    """Fetch commit information from the API, and save it for the tag."""
    if settings.STATIC_BUILD:  # pragma: no cover
        # Static builds request every page during build, which can ratelimit it.
        # Instead, we return some fake data.
        tag.last_commit = Commit(
            sha="68da80efc00d9932a209d5cccd8d344cec0f09ea",
            message="Initial Commit\n\nTHIS IS FAKE DEMO DATA",
            date=datetime.datetime(2018, 2, 3, 12, 20, 26, tzinfo=datetime.UTC),
            authors=json.dumps([{"name": "Joseph", "email": "joseph@josephbanks.me"}]),
        )
        return

    path = "/bot/resources/tags"
    if tag.group:
        path += f"/{tag.group}"
    path += f"/{tag.name}.md"

    # Fetch and set the commit
    with github_client() as client:
        response = client.get("/repos/python-discord/bot/commits", params={"path": path})
        if (
            # We want to hop out early in three cases:
            # - We got a forbidden response. (GitHub wrongfully uses this for rate limits.)
            # - We got ratelimited.
            response.status_code in (HTTPStatus.FORBIDDEN, HTTPStatus.TOO_MANY_REQUESTS)
            # - GitHub has unicorn time again and is returning 5xx codes.
            or int(response.status_code / 100) == 5
        ):  # pragma: no cover
            log.warning(
                "Received code %d from GitHub for commit history for bot file %r",
                response.status_code, path,
            )
            # We hop out early because otherwise, these failures may result in the
            # overall request to the tag page breaking.
            return

        # This should only be permanent issues from here, such as bad requests.
        response.raise_for_status()
        data = response.json()[0]

    commit = data["commit"]
    author, committer = commit["author"], commit["committer"]

    date = (
        datetime.datetime
        .strptime(committer["date"], settings.GITHUB_TIMESTAMP_FORMAT)
        .replace(tzinfo=datetime.UTC)
    )

    if author["email"] == committer["email"]:
        authors = [author]
    else:
        authors = [author, committer]

    commit_obj, _ = Commit.objects.get_or_create(
        sha=data["sha"],
        message=commit["message"],
        date=date,
        authors=json.dumps(authors),
    )
    tag.last_commit = commit_obj
    tag.save()


def record_tags(tags: list[Tag]) -> None:
    """Sync the database with an updated set of tags."""
    with transaction.atomic():
        # Remove any tags that we don't want to keep in the future
        Tag.objects.exclude(name__in=(tag.name for tag in tags)).delete()

        # Upsert the data!
        Tag.objects.bulk_create(
            tags,
            update_conflicts=True,
            # last_commit is not included here. We want to keep that
            # from the tag that might already be in the database.
            update_fields=('last_updated', 'sha', 'group', 'body'),
            unique_fields=('name',),
        )

    # Drop old, unused commits
    Commit.objects.filter(tag__isnull=True).delete()


def _refresh_tags_in_background() -> threading.Thread | None:
    """Fetch and record updated tags in a daemon thread unless a refresh is already running."""
    if not _tag_refresh_lock.acquire(blocking=False):
        return None

    def _worker() -> None:
        try:
            tags = fetch_tags()
            record_tags(tags)
        except httpx2.HTTPError as error:
            log.warning("Failed to refresh tags from GitHub: %r", error)
        except Exception:
            log.exception("Unexpected error while refreshing tags in background.")
        finally:
            close_old_connections()
            connection.close()
            _tag_refresh_lock.release()

    try:
        thread = threading.Thread(target=_worker, name="tag-refresh", daemon=True)
        thread.start()
    except Exception:
        _tag_refresh_lock.release()
        raise
    return thread


def get_tags() -> list[Tag]:
    """Return a list of all tags visible to the application, from the cache or API."""
    if settings.STATIC_BUILD:  # pragma: no cover
        return get_tags_static()

    last_update = (
        Tag.objects.values_list("last_updated", flat=True)
        .order_by("last_updated").first()
    )

    if last_update is None:
        try:
            tags = fetch_tags()
        except httpx2.HTTPError as error:
            raise TagUpdateError(
                "Failed to fetch tags from GitHub, also have no stale cache to fall back on."
            ) from error
        record_tags(tags)
        return list(Tag.objects.all())

    if timezone.now() >= (last_update + TAG_CACHE_TTL):
        _refresh_tags_in_background()

    return list(Tag.objects.all())


def get_tag(path: str, *, skip_sync: bool = False) -> Tag | list[Tag]:
    """
    Return a tag based on the search location.

    If certain tag data is out of sync (for instance a commit date is missing),
    an extra request will be made to sync the information.

    The tag name and group must match. If only one argument is provided in the path,
    it's assumed to either be a group name, or a no-group tag name.

    If it's a group name, a list of tags which belong to it is returned.
    """
    path = path.split("/")
    if len(path) == 2:
        group, name = path
    else:
        name = path[0]
        group = None

    matches = []
    for tag in get_tags():
        if tag.name == name and tag.group == group:
            if tag.last_commit is None and not skip_sync:
                set_tag_commit(tag)
            return tag
        elif tag.group == name and group is None:  # noqa: RET505
            matches.append(tag)

    if matches:
        return matches

    raise Tag.DoesNotExist


def get_tag_category(tags: list[Tag] | None = None, *, collapse_groups: bool) -> dict[str, dict]:
    """
    Generate context data for `tags`, or all tags if None.

    If `tags` is None, `get_tag` is used to populate the data.
    If `collapse_groups` is True, tags with parent groups are not included in the list,
    and instead the parent itself is included as a single entry with it's sub-tags
    in the description.
    """
    if not tags:
        tags = get_tags()

    data = []
    groups = {}

    # Create all the metadata for the tags
    for tag in tags:
        if tag.group is None or not collapse_groups:
            content = frontmatter.parse(tag.body)[1]
            data.append({
                "title": tag.name,
                "description": markdown.markdown(content, extensions=["pymdownx.superfences"]),
                "icon": "fas fa-tag",
            })
        else:
            if tag.group not in groups:
                groups[tag.group] = {
                    "title": tag.group,
                    "description": [tag.name],
                    "icon": "fas fa-tags",
                }
            else:
                groups[tag.group]["description"].append(tag.name)

    # Flatten group description into a single string
    for group in groups.values():
        # If the following string is updated, make sure to update it in the frontend JS as well
        group["description"] = "Contains the following tags: " + ", ".join(group["description"])
        data.append(group)

    # Sort the tags, and return them in the proper format
    return {tag["title"]: tag for tag in sorted(data, key=lambda tag: tag["title"].casefold())}


def get_category_pages(path: Path) -> dict[str, dict]:
    """Get all page names and their metadata at a category path."""
    # Special handling for tags
    if path == Path(__file__).parent / "resources/tags":
        return get_tag_category(collapse_groups=True)

    pages = {}

    for item in path.glob("*.md"):
        # Only list page if there is no category with the same name
        if item.is_file() and not item.with_suffix("").is_dir():
            pages[item.stem] = frontmatter.load(item).metadata

    return pages


def get_page(path: Path) -> tuple[str, dict]:
    """Get one specific page."""
    if not path.is_file():
        raise Http404("Page not found.")

    metadata, content = frontmatter.parse(path.read_text(encoding="utf-8"))
    toc_depth = metadata.get("toc", 1)

    md = markdown.Markdown(
        extensions=[
            "extra",
            # Empty string for marker to disable text searching for [TOC]
            # By using a metadata key instead, we save time on long markdown documents
            TocExtension(permalink=True, marker="", toc_depth=toc_depth)
        ]
    )
    html = md.convert(content)

    # Don't set the TOC if the metadata does not specify one
    if "toc" in metadata:
        metadata["toc"] = md.toc

    return str(html), metadata
