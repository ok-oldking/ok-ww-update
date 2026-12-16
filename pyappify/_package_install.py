"""Read installed state without importing the updater command at startup."""
import json
import os
import sys

PACKAGE_FILE = "pyappify-package.json"
UPDATE_DIR = ".update"
PACKAGE_DIR_ENV = "PYAPPIFY_PACKAGE_DIR"


class PackageUpdateError(RuntimeError):
    """An update package cannot be listed, downloaded or prepared."""


def find_app_dir(environ=None, executable=None):
    """The app folder holding pyappify-package.json, or None for other installs."""
    environ = os.environ if environ is None else environ
    candidates = []
    executable = executable or sys.executable
    if executable:
        # data/apps/<name>/python/python.exe (Windows) or python/bin/python.
        python_dir = os.path.dirname(os.path.abspath(executable))
        candidates.append(os.path.dirname(python_dir))
        candidates.append(os.path.dirname(os.path.dirname(python_dir)))
    # A nested portable process can inherit its parent's package directory.
    if environ.get(PACKAGE_DIR_ENV):
        candidates.append(environ[PACKAGE_DIR_ENV])
    for candidate in candidates:
        if candidate and os.path.isfile(os.path.join(candidate, PACKAGE_FILE)):
            return os.path.abspath(candidate)
    return None


def is_package_install():
    return find_app_dir() is not None


def read_package(app_dir=None):
    app_dir = app_dir or find_app_dir()
    if not app_dir:
        raise PackageUpdateError("This app was not installed from an update package")
    with open(os.path.join(app_dir, PACKAGE_FILE), "r", encoding="utf-8-sig") as source:
        return json.load(source)


def installed_version(app_dir=None):
    """The installed version, or None when the app is no package install."""
    app_dir = app_dir or find_app_dir()
    if not app_dir:
        return None
    try:
        return read_package(app_dir).get("version") or None
    except (OSError, ValueError):
        return None


def remove_leftovers(app_dir=None):
    """Delete files a previous update could not delete while they were in use."""
    app_dir = app_dir or find_app_dir()
    if app_dir and os.path.isfile(os.path.join(app_dir, UPDATE_DIR, "leftovers.json")):
        from . import package_apply

        package_apply.remove_leftovers(app_dir)
