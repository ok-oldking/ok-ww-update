"""Updates from update packages: no git and no pip on the user's machine.

Apps packaged by the PyAppify action with ``package_update: true`` carry
``data/apps/<name>/pyappify-package.json``: the app's version, where updates
come from (``update.sources``) and the size and sha256 of every file. This
module lists versions and downloads the package for one; the files are
replaced by :mod:`pyappify.package_apply` once the app has exited.

Sources (``update.sources`` in pyappify.yml, tried in order unless the user
picked one with :func:`set_update_source`):

- ``github``: the releases of ``repo``. Each release has the index
  ``<app>-<platform>-<profile>-update.json`` plus the full and incremental
  packages it names. Release notes are the GitHub release bodies.
- ``http``: a folder (``url``) holding the latest index and its packages.
- ``mirrorchyan``: MirrorChyan resource ``rid``. Version and notes come from
  MirrorChyan; downloads need the user's CDK (:func:`set_mirrorchyan_cdk`),
  without one the package comes from the next source.

The index lists the full package and incremental packages from earlier
versions; the incremental one matching the installed version is used, the
full package otherwise, or when the installed files no longer match.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile

from . import _process, package_range
from ._state import get_logger
from .versions import is_greater_version, is_release_version, sort_version_tags

from ._package_install import (
    PACKAGE_FILE, UPDATE_DIR, PACKAGE_DIR_ENV, PackageUpdateError, find_app_dir,
    installed_version, is_package_install, read_package, remove_leftovers,
)

PORTABLE_LAUNCHER_API = 1
SETTINGS_FILE = "update-settings.json"
JOB_FILE = "package-job.json"
APPLY_SCRIPT = "package_apply.py"
CHANGES_FILE = "changes.json"
SOURCE_ENV = "PYAPPIFY_UPDATE_SOURCE"
CDK_ENV = "PYAPPIFY_MIRRORCHYAN_CDK"

SOURCE_GITHUB = "github"
SOURCE_HTTP = "http"
SOURCE_MIRRORCHYAN = "mirrorchyan"
SOURCE_TYPES = (SOURCE_GITHUB, SOURCE_HTTP, SOURCE_MIRRORCHYAN)

GITHUB_API = "https://api.github.com"
GITHUB_DOWNLOAD = "https://github.com/{repo}/releases/download/{tag}/{name}"
GITHUB_LATEST_DOWNLOAD = "https://github.com/{repo}/releases/latest/download/{name}"
MIRRORCHYAN_API = "https://mirrorchyan.com/api/resources/{rid}/latest"
MIRRORCHYAN_ERRORS = {
    1001: "invalid request parameters",
    7001: "the MirrorChyan CDK has expired",
    7002: "the MirrorChyan CDK is invalid",
    7003: "the MirrorChyan CDK reached today's download limit",
    7004: "the MirrorChyan CDK is not for this app",
    7005: "the MirrorChyan CDK is blocked",
    8001: "MirrorChyan has no package of this app for this system or channel",
    8002: "MirrorChyan: invalid os",
    8003: "MirrorChyan: invalid arch",
    8004: "MirrorChyan: invalid channel",
    8009: "a test CDK cannot download this package",
}
MIRRORCHYAN_CDK_ERRORS = (7001, 7002, 7003, 7004, 7005, 8009)
CHUNK = 1024 * 256
APP_EXIT_TIMEOUT_SECONDS = 10


class MirrorChyanError(PackageUpdateError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


# --- the installed package ----------------------------------------------------


def install_portable_launcher(previous_hashes=()):
    """Promote a verified launcher after a legacy update.

    Supply only trusted SHA-256 hashes of older builds of this app. The normal
    applier handles later upgrades using the previous manifest instead.
    """
    from . import package_apply

    app_dir = find_app_dir()
    if not app_dir:
        return False
    # The normal applier maintains existing launchers. Avoid reading a large
    # manifest on every launch once a legacy migration has completed.
    target = package_apply.launcher_path(app_dir)
    if not target:
        return False
    stamp = os.path.join(app_dir, UPDATE_DIR, "launcher-migrated.json")

    def migration_key():
        info = os.stat(target)
        return [list(previous_hashes), info.st_size, info.st_mtime_ns, info.st_ino]

    if os.path.lexists(target):
        if not previous_hashes:
            return False
        try:
            if package_apply.read_json(stamp) == migration_key():
                return False
        except (OSError, ValueError):
            pass
    package = read_package(app_dir)
    if not package.get("files", {}).get(package_apply.PORTABLE_LAUNCHER):
        return False
    try:
        installed = package_apply.sync_launcher(app_dir, package, previous_hashes)
        if previous_hashes and os.path.isfile(target):
            try:
                os.makedirs(os.path.dirname(stamp), exist_ok=True)
                with open(stamp, "w", encoding="utf-8") as output:
                    json.dump(migration_key(), output)
            except OSError:
                pass  # A read-only installation can repeat the check next time.
        return installed
    except package_apply.ApplyError as error:
        raise PackageUpdateError(str(error)) from error


# --- settings: chosen source and MirrorChyan CDK -------------------------------


def _settings_path(app_dir):
    return os.path.join(app_dir, SETTINGS_FILE)


def _read_settings(app_dir):
    try:
        with open(_settings_path(app_dir), "r", encoding="utf-8") as source:
            settings = json.load(source)
        return settings if isinstance(settings, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_settings(app_dir, settings):
    with open(_settings_path(app_dir), "w", encoding="utf-8") as target:
        json.dump(settings, target, indent=2)


def _sources(package, settings=None):
    """The package's update sources, plus MirrorChyan when the app set its rid
    (:func:`set_mirrorchyan_rid`) and the package lists none."""
    update = package.get("update") if isinstance(package.get("update"), dict) else {}
    sources = [dict(source) for source in update.get("sources") or [] if isinstance(source, dict)]
    for source in sources:
        source["type"] = str(source.get("type") or SOURCE_GITHUB).lower()
    sources = [source for source in sources if source["type"] in SOURCE_TYPES]
    if not sources and package.get("repository"):
        sources = [{"type": SOURCE_GITHUB}]
    app_rid = (settings or {}).get("mirrorchyan_rid")
    if app_rid and not any(source["type"] == SOURCE_MIRRORCHYAN for source in sources):
        sources.append({"type": SOURCE_MIRRORCHYAN, "rid": app_rid})
    for source in sources:
        if source["type"] == SOURCE_GITHUB and not source.get("repo"):
            source["repo"] = package.get("repository")
    return [source for source in sources if _source_complete(source)]


def _source_complete(source):
    key = {SOURCE_GITHUB: "repo", SOURCE_HTTP: "url", SOURCE_MIRRORCHYAN: "rid"}[source["type"]]
    return bool(source.get(key))


def _cdk(app_dir):
    return (os.environ.get(CDK_ENV) or _read_settings(app_dir).get("mirrorchyan_cdk") or "").strip()


def get_update_sources():
    """The configured sources, the selected one and whether a MirrorChyan CDK is set."""
    app_dir = find_app_dir()
    package = read_package(app_dir)
    settings = _read_settings(app_dir)
    sources = _sources(package, settings)
    mirrorchyan = next((source for source in sources if source["type"] == SOURCE_MIRRORCHYAN), None)
    return {
        "sources": [source["type"] for source in sources],
        "selected": _ordered_sources(app_dir, sources)[0]["type"] if sources else None,
        # Whether the user picked the source (set_update_source), e.g. on the app's first run.
        "chosen": bool(settings.get("source")),
        "has_mirrorchyan_cdk": bool(_cdk(app_dir)),
        "mirrorchyan_rid": mirrorchyan["rid"] if mirrorchyan else None,
    }


def set_update_source(source_type):
    """Use ``source_type`` (github, http or mirrorchyan) first; empty restores the order."""
    app_dir = find_app_dir()
    types = [source["type"] for source in _sources(read_package(app_dir), _read_settings(app_dir))]
    if source_type and source_type not in types:
        raise ValueError("Update source {!r} is not configured; choose from {}".format(source_type, types))
    settings = _read_settings(app_dir)
    if source_type:
        settings["source"] = source_type
    else:
        settings.pop("source", None)
    _write_settings(app_dir, settings)
    return get_update_sources()


def set_mirrorchyan_cdk(cdk):
    """Store the user's MirrorChyan CDK for downloads; empty removes it."""
    if not isinstance(cdk, str):
        raise TypeError("cdk must be a string")
    app_dir = find_app_dir()
    settings = _read_settings(app_dir)
    if cdk.strip():
        settings["mirrorchyan_cdk"] = cdk.strip()
    else:
        settings.pop("mirrorchyan_cdk", None)
    _write_settings(app_dir, settings)
    return get_update_sources()


def set_mirrorchyan_rid(rid):
    """Offer MirrorChyan resource ``rid`` as a source when the package lists none;
    empty removes it. For apps that know their rid themselves."""
    if not isinstance(rid, str):
        raise TypeError("rid must be a string")
    app_dir = find_app_dir()
    settings = _read_settings(app_dir)
    if (settings.get("mirrorchyan_rid") or "") != rid.strip():
        if rid.strip():
            settings["mirrorchyan_rid"] = rid.strip()
        else:
            settings.pop("mirrorchyan_rid", None)
        _write_settings(app_dir, settings)
    return get_update_sources()


def check_mirrorchyan_cdk(cdk, rid=None, timeout=10):
    """Ask MirrorChyan whether ``cdk`` is valid for ``rid`` (default: the configured source).

    Returns ``{"valid", "code", "message", "expires_at"}``: ``code`` is
    MirrorChyan's (0 when valid), ``expires_at`` the CDK's expiry as a Unix
    time when MirrorChyan gives it. Raises PackageUpdateError when MirrorChyan
    cannot be reached. The CDK is never logged.
    """
    if not isinstance(cdk, str) or not cdk.strip():
        raise ValueError("cdk must be a non-empty string")
    if rid:
        source, current = {"type": SOURCE_MIRRORCHYAN, "rid": rid}, installed_version()
    else:
        app_dir = find_app_dir()
        package = read_package(app_dir)
        source = next((item for item in _sources(package, _read_settings(app_dir))
                       if item["type"] == SOURCE_MIRRORCHYAN), None)
        if source is None:
            raise PackageUpdateError("No MirrorChyan source is configured")
        current = package.get("version")
    try:
        data = _mirrorchyan_query(source, {}, current, cdk.strip(), timeout)
    except MirrorChyanError as error:
        if error.code in MIRRORCHYAN_CDK_ERRORS:
            return {"valid": False, "code": error.code, "message": MIRRORCHYAN_ERRORS.get(error.code, str(error)),
                    "expires_at": None}
        raise
    expires = data.get("cdk_expired_time")
    return {"valid": True, "code": 0, "message": "",
            "expires_at": int(expires) if isinstance(expires, (int, float)) and expires else None}


def mirrorchyan_purchase_url(rid, source=None, language=None):
    """The MirrorChyan page where users buy a CDK for ``rid``; ``source`` tells
    MirrorChyan where the buyer came from."""
    page = "zh" if not language or str(language).lower().startswith("zh") else "en"
    params = {"rid": rid}
    if source:
        params["source"] = source
    return "https://mirrorchyan.com/{}/projects?{}".format(page, urllib.parse.urlencode(params))


def _ordered_sources(app_dir, sources):
    selected = os.environ.get(SOURCE_ENV) or _read_settings(app_dir).get("source")
    first = [source for source in sources if source["type"] == selected]
    return first + [source for source in sources if source["type"] != selected]


# --- HTTP ---------------------------------------------------------------------


def _user_agent():
    return "pyappify-package-update"


def _open(url, timeout, headers=None):
    request = urllib.request.Request(url, headers={"User-Agent": _user_agent(), **(headers or {})})
    return urllib.request.urlopen(request, timeout=timeout)


def _get_json(url, timeout, headers=None):
    with _open(url, timeout, headers) as response:
        return json.loads(response.read().decode("utf-8-sig"))


def _github_headers():
    token = os.environ.get("PYAPPIFY_GITHUB_TOKEN")
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    return headers


def _download(url, target, sha256, timeout, exit_event, log):
    """Download ``url`` to ``target`` and check its sha256; return ``target``."""
    os.makedirs(os.path.dirname(target), exist_ok=True)
    partial = target + ".part"
    digest = hashlib.sha256()
    with _open(url, timeout) as response, open(partial, "wb") as output:
        total = int(response.headers.get("Content-Length") or 0)
        done = 0
        next_report = 0
        for chunk in iter(lambda: response.read(CHUNK), b""):
            _process._raise_if_exit_requested(exit_event)
            output.write(chunk)
            digest.update(chunk)
            done += len(chunk)
            if total and done >= next_report:
                log.info("pyappify downloaded %d%% of %s", done * 100 // total, os.path.basename(target))
                next_report += max(total // 10, 1)
    if sha256 and digest.hexdigest().lower() != str(sha256).lower():
        os.remove(partial)
        raise PackageUpdateError("{} does not match its sha256".format(os.path.basename(target)))
    os.replace(partial, target)
    return target


def _mirrorchyan_query(source, package, current_version, cdk, timeout):
    params = {
        "current_version": current_version or "",
        "user_agent": "pyappify",
        "channel": source.get("channel") or "stable",
    }
    for key in ("os", "arch"):
        if source.get(key):
            params[key] = source[key]
    if cdk:
        params["cdk"] = cdk
    url = MIRRORCHYAN_API.format(rid=urllib.parse.quote(source["rid"])) + "?" + urllib.parse.urlencode(params)
    try:
        with _open(url, timeout) as response:
            payload = json.loads(response.read().decode("utf-8-sig"))
    except urllib.error.HTTPError as error:
        # The body carries the business code; never show the URL, it holds the CDK.
        try:
            payload = json.loads(error.read().decode("utf-8-sig"))
        except Exception:
            raise PackageUpdateError("MirrorChyan answered HTTP {}".format(error.code)) from None
    except (urllib.error.URLError, OSError) as error:
        raise PackageUpdateError("Cannot reach MirrorChyan: {}".format(getattr(error, "reason", error))) from None
    code = payload.get("code") if isinstance(payload, dict) else None
    if code != 0:
        message = MIRRORCHYAN_ERRORS.get(code) or str(payload.get("msg") or "unknown error")
        raise MirrorChyanError(code, "MirrorChyan error {}: {}".format(code, message))
    data = payload.get("data")
    if not isinstance(data, dict) or not data.get("version_name"):
        raise PackageUpdateError("MirrorChyan returned no version")
    return data


# --- version list -------------------------------------------------------------


def _note_lines(text):
    lines = []
    for raw in str(text or "").replace("\r\n", "\n").split("\n"):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        for bullet in ("- ", "* ", "• "):
            if line.startswith(bullet):
                line = line[len(bullet):].strip()
                break
        if line:
            lines.append(line)
    return lines


def _relation(version, current):
    if not current:
        return "other"
    if str(version).lstrip("v") == str(current).lstrip("v"):
        return "current"
    if is_greater_version(version, current):
        return "newer"
    if is_greater_version(current, version):
        return "older"
    return "other"


def _entries(notes_by_version, current, number_versions):
    versions = sort_version_tags(list(notes_by_version))[:number_versions]
    entries = []
    for index, version in enumerate(versions):
        previous = versions[index + 1] if index + 1 < len(versions) else None
        entries.append({
            "version": version,
            "previous_version": previous,
            "update_note": notes_by_version[version],
            "kind": "tag",
            "title": version,
            "commit": "",
            "relation": _relation(version, current),
        })
    return entries


def _github_versions(source, package, release_only, number_versions, timeout):
    repo = source["repo"]
    index_name = package["index_name"]
    notes = {}
    try:
        releases = _get_json("{}/repos/{}/releases?per_page={}".format(
            GITHUB_API, repo, min(100, max(number_versions * 3, 10))), timeout, _github_headers())
    except (urllib.error.URLError, OSError, ValueError) as error:
        # Rate limited or blocked API: the latest release's index still downloads.
        get_logger().warning("pyappify could not list GitHub releases (%s); using the latest index", error)
        index = _get_json(GITHUB_LATEST_DOWNLOAD.format(repo=repo, name=index_name), timeout)
        return {index["version"]: _note_lines(index.get("notes"))}
    for release in releases:
        if release.get("draft"):
            continue
        tag = release.get("tag_name")
        if not tag or (release_only and (release.get("prerelease") or not is_release_version(tag))):
            continue
        if not any(asset.get("name") == index_name for asset in release.get("assets") or []):
            continue
        notes[tag] = _note_lines(release.get("body"))
    return notes


def _http_versions(source, package, release_only, timeout):
    index = _get_json(_join_url(source["url"], package["index_name"]), timeout)
    notes = {index["version"]: _note_lines(index.get("notes"))}
    for item in index.get("history") or []:
        if isinstance(item, dict) and item.get("version"):
            notes.setdefault(item["version"], _note_lines(item.get("notes")))
    if release_only:
        notes = {version: value for version, value in notes.items() if is_release_version(version)}
    return notes


def _mirrorchyan_versions(source, package, current, app_dir, timeout):
    # Without the CDK: a query with it hands out a download link, which counts
    # against the CDK's daily downloads, and the version and notes need none.
    data = _mirrorchyan_query(source, package, current, "", timeout)
    return {data["version_name"]: _note_lines(data.get("release_note"))}


def get_version_list(number_versions=10, release_only=True, timeout=120, exit_event=None):
    """Versions from the first source that answers, newest first."""
    app_dir = find_app_dir()
    package = read_package(app_dir)
    current = package.get("version")
    sources = _ordered_sources(app_dir, _sources(package, _read_settings(app_dir)))
    if not sources:
        raise PackageUpdateError("pyappify-package.json lists no update source")
    errors = []
    for source in sources:
        _process._raise_if_exit_requested(exit_event)
        try:
            if source["type"] == SOURCE_GITHUB:
                notes = _github_versions(source, package, release_only, number_versions, timeout)
            elif source["type"] == SOURCE_HTTP:
                notes = _http_versions(source, package, release_only, timeout)
            else:
                notes = _mirrorchyan_versions(source, package, current, app_dir, timeout)
        except (PackageUpdateError, urllib.error.URLError, OSError, ValueError, KeyError) as error:
            get_logger().warning("pyappify update source %s failed: %s", source["type"], error)
            errors.append("{}: {}".format(source["type"], error))
            continue
        if current and current not in notes:
            notes[current] = []
        return _entries(notes, current, number_versions)
    raise PackageUpdateError("No update source answered ({})".format("; ".join(errors)))


# --- choosing and downloading a package ---------------------------------------


def _join_url(base, name):
    return base.rstrip("/") + "/" + urllib.parse.quote(name)


def _index_location(source, package, version):
    """(index url, base url of its files) of ``version`` at a GitHub or HTTP source."""
    name = package["index_name"]
    if source["type"] == SOURCE_GITHUB:
        url = GITHUB_DOWNLOAD.format(repo=source["repo"], tag=urllib.parse.quote(version, safe=""), name=name)
    else:
        url = _join_url(source["url"], name)
    return url, url.rsplit("/", 1)[0]


def _package_priority(item):
    # Try prebuilt deltas first. Preserve source preference for the first attempt
    # at each full package, then fall back to whole downloads if ranges failed.
    _, _, kind, source, _ = item
    if kind == "incremental":
        return 0
    if kind == "ranged" or source == SOURCE_MIRRORCHYAN:
        return 1
    return 2


def _package_plan(app_dir, package, version, timeout):
    """[(url, sha256, kind, source, size)] to try for ``version``, best first.

    ``ranged`` items name a full package to read the changed files from with
    range requests (:mod:`pyappify.package_range`)."""
    current = package.get("version")
    plan = []
    notes = []
    errors = []
    mirror_planned = False
    for source in _ordered_sources(app_dir, _sources(package, _read_settings(app_dir))):
        try:
            if source["type"] == SOURCE_MIRRORCHYAN:
                if mirror_planned:
                    continue
                cdk = _cdk(app_dir)
                if not cdk:
                    continue
                data = _mirrorchyan_query(source, package, current, cdk, timeout)
                if data["version_name"] != version or not data.get("url"):
                    continue
                # Each GET costs CDK quota. Schedule one whole transfer, even for a
                # range-capable full ZIP or a manifest with multiple mirror entries.
                kind = "incremental" if data.get("update_type") == "incremental" else "full"
                plan.append((data["url"], data.get("sha256"), kind, SOURCE_MIRRORCHYAN, data.get("filesize")))
                mirror_planned = True
                notes = notes or _note_lines(data.get("release_note"))
                continue
            index_url, base = _index_location(source, package, version)
            index = _get_json(index_url, timeout)
            if index.get("version") != version:
                errors.append("{} offers {}, not {}".format(source["type"], index.get("version"), version))
                continue
            notes = notes or _note_lines(index.get("notes"))
            for field in ("format", "app", "profile", "platform"):
                if field in index and index[field] != package.get(field):
                    raise PackageUpdateError("Update index has a different {}".format(field))
            delta = next((item for item in index.get("deltas") or [] if item.get("from") == current), None)
            if delta:
                plan.append((_join_url(base, delta["file"]), delta.get("sha256"), "incremental", source["type"],
                             delta.get("size")))
            full = index.get("full") or {}
            if full.get("file"):
                full_url = _join_url(base, full["file"])
                plan.append((full_url, None, "ranged", source["type"], full.get("size")))
                plan.append((full_url, full.get("sha256"), "full", source["type"], full.get("size")))
        except MirrorChyanError as error:
            errors.append(str(error))
        except (PackageUpdateError, urllib.error.URLError, OSError, ValueError, KeyError) as error:
            errors.append("{}: {}".format(source["type"], error))
    if not plan:
        raise PackageUpdateError("No update package for {} ({})".format(version, "; ".join(errors) or "no source"))
    plan.sort(key=_package_priority)
    return plan, notes


def _fits_installed(app_dir, package, package_path, version):
    """Whether an incremental package's base files match what is installed."""
    from . import package_apply

    with zipfile.ZipFile(package_path) as zip_file:
        writes, deletes, _dirs, _new, incremental = package_apply.plan_changes(zip_file, package, version)
    if not incremental:
        return True
    try:
        package_apply.check_base(app_dir, package, writes, deletes, get_logger())
    except package_apply.ApplyError as error:
        get_logger().warning("pyappify cannot use the incremental package: %s", error)
        return False
    return True


def _relaunch_info():
    original = getattr(sys, "orig_argv", None) or [sys.executable] + sys.argv
    return {
        "argv": [sys.executable] + list(original[1:]),
        "cwd": os.getcwd(),
        "pythonpath": os.environ.get("PYTHONPATH"),
    }


def _console_python():
    directory, name = os.path.split(sys.executable)
    if name.lower() == "pythonw.exe" and os.path.isfile(os.path.join(directory, "python.exe")):
        return os.path.join(directory, "python.exe")
    return sys.executable


def update_to_version(version, timeout=300, exit_event=None, language=None, start=True,
                      relaunch=None, pid=None, repair=False):
    """Download the package for ``version`` and start the applier.

    The app must exit for the files to be replaced; the applier stops it after
    ``APP_EXIT_TIMEOUT_SECONDS`` and restarts it on the new version.
    """
    log = get_logger()
    app_dir = find_app_dir()
    package = read_package(app_dir)
    current = package.get("version")
    update_dir = os.path.join(app_dir, UPDATE_DIR)
    os.makedirs(update_dir, exist_ok=True)
    remove_leftovers(app_dir)

    plan, notes = _package_plan(app_dir, package, version, timeout)
    if repair:
        plan = [item for item in plan if item[2] == "full"]
        if not plan:
            raise PackageUpdateError("No full package available for repair")
    chosen = None
    full_fallback = None
    errors = []
    for url, sha256, kind, source, size in plan:
        _process._raise_if_exit_requested(exit_event)
        if chosen is not None:
            # A successful free download must not leave a paid link for the
            # applier to fetch on a later installation failure.
            if kind == "full" and source != SOURCE_MIRRORCHYAN:
                full_fallback = {"url": url, "sha256": sha256}
                break
            continue
        if kind == "ranged":
            target = os.path.join(update_dir, "incremental.zip")
            try:
                log.info("pyappify reading the changed files of %s from the full package at %s", version, source)
                result = package_range.build_incremental(url, size, package, version, target, timeout,
                                                         _user_agent(), exit_event, log)
                log.info("pyappify fetched %.1f MB in %d requests instead of the full package",
                         result["fetched"] / 1024 ** 2, result["requests"])
            except InterruptedError:
                raise
            except (package_range.RangeError, urllib.error.URLError, OSError, ValueError) as error:
                log.info("pyappify will download the full package: %s", error)
                errors.append("{} ranged: {}".format(source, error))
                continue
            kind = "incremental"
        else:
            target = os.path.join(update_dir, "{}.zip".format(kind))
            try:
                log.info("pyappify downloading the %s package of %s from %s", kind, version, source)
                _download(url, target, sha256, timeout, exit_event, log)
            except InterruptedError:
                raise
            except (PackageUpdateError, urllib.error.URLError, OSError) as error:
                errors.append("{} {}: {}".format(source, kind, error))
                continue
        if kind == "incremental":
            from .package_apply import ApplyError
            try:
                if not _fits_installed(app_dir, package, target, version):
                    errors.append("incremental package does not fit the installed files")
                    continue
            except (ApplyError, zipfile.BadZipFile, ValueError) as error:
                errors.append("invalid incremental package: {}".format(error))
                continue
        chosen = (target, kind)
    if chosen is None:
        raise PackageUpdateError("Cannot download {} ({})".format(version, "; ".join(errors)))

    job = {
        "app_dir": app_dir,
        "version": version,
        "previous_version": current,
        "repair": repair,
        "package_path": chosen[0],
        "kind": chosen[1],
        "full_fallback": full_fallback,
        "update_note": notes,
        "pid": os.getpid() if pid is None else pid,
        "exit_timeout": APP_EXIT_TIMEOUT_SECONDS,
        "relaunch": relaunch or _relaunch_info(),
        "cleanup": [os.path.join(update_dir, "incremental.zip"), os.path.join(update_dir, "full.zip")],
    }
    job_path = os.path.join(update_dir, JOB_FILE)
    with open(job_path, "w", encoding="utf-8") as target:
        json.dump(job, target, indent=2, ensure_ascii=False)
    # The applier runs from a copy: it replaces this package's own files.
    script = os.path.join(update_dir, APPLY_SCRIPT)
    shutil.copyfile(os.path.join(os.path.dirname(os.path.abspath(__file__)), APPLY_SCRIPT), script)
    _process._raise_if_exit_requested(exit_event)
    if start:
        _start_applier(script, job_path, update_dir)
        log.info("pyappify prepared the %s update to %s; the app will restart", chosen[1], version)
    return {
        "updated": True,
        "version": version,
        "restart_required": True,
        "update_note": notes,
        "package": chosen[1],
        "job_path": job_path,
    }


def _start_applier(script, job_path, cwd):
    command = [_console_python(), "-I", script, job_path]
    kwargs = {"cwd": cwd, "close_fds": True}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NEW_CONSOLE
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(command, **kwargs)


# --- command line: the archive's updater cmd -------------------------------------


def main(argv=None):
    """Console updater: show the newest version and its notes, then update."""
    import argparse

    parser = argparse.ArgumentParser(prog="python -m pyappify.package_update")
    parser.add_argument("--repair", action="store_true", help="verify and repair managed files using the full ZIP")
    parser.add_argument("--list", action="store_true", help="only list versions")
    parser.add_argument("--version", help="update to this version instead of the newest")
    parser.add_argument("--source", choices=SOURCE_TYPES, help="use this update source first")
    parser.add_argument("--cdk", help="store this MirrorChyan CDK ('' removes it)")
    parser.add_argument("--all", action="store_true", help="include pre-releases")
    parser.add_argument("--yes", action="store_true", help="do not ask before updating")
    parser.add_argument("--run-cmd", help="the cmd that starts the app after the update")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)

    if args.cdk is not None:
        set_mirrorchyan_cdk(args.cdk)
        print("MirrorChyan CDK {}.".format("saved" if args.cdk.strip() else "removed"))
    if args.source:
        set_update_source(args.source)
    current = installed_version()
    print("Installed version: {}".format(current))
    entries = get_version_list(release_only=not args.all)
    for entry in entries:
        print("  {:<20} {}".format(entry["version"], entry["relation"]))
    if args.list:
        return 0
    target = args.version or (current if args.repair else None) or next((entry["version"] for entry in entries if entry["relation"] == "newer"), None)
    if not target:
        print("The app is up to date.")
        return 0
    entry = next((item for item in entries if item["version"] == target), {"update_note": []})
    print("\nUpdate to {}:".format(target))
    for note in entry["update_note"]:
        print("  - {}".format(note))
    if not args.yes:
        try:
            if input("\nUpdate now? [y/N] ").strip().lower() not in ("y", "yes"):
                return 0
        except (EOFError, KeyboardInterrupt):
            return 0
    relaunch = None
    if args.run_cmd:
        relaunch = {"argv": [os.environ.get("ComSpec", "cmd.exe"), "/c", os.path.abspath(args.run_cmd)],
                    "cwd": os.path.dirname(os.path.abspath(args.run_cmd)), "pythonpath": None}
    # This console is not the app: the applier need not wait for it.
    result = update_to_version(target, relaunch=relaunch, pid=0, repair=args.repair)
    print("Downloaded the {} package. The updater window applies it.".format(result["package"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
