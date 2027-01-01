#!/usr/bin/env python3
"""Verify the separate server module's canonical core linkage without builds.

Without independent expected inputs, this proves only the declared dependency.
It does not prove linkage to an adjacent core checkout or any plugin ABI.
Go resolves in a temporary manifest copy; the original go.mod/go.sum stay intact.
"""

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

CORE_MODULE = "github.com/rulego/rulego"
SERVER_MODULE = CORE_MODULE + "/server"
CANONICAL_ORIGIN = "https://github.com/rulego/rulego"
VERSION_NUMBER = r"(?:0|[1-9][0-9]*)"
PRERELEASE_IDENTIFIER = r"(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
MODULE_VERSION = re.compile(
    rf"v{VERSION_NUMBER}\.{VERSION_NUMBER}\.{VERSION_NUMBER}"
    rf"(?:-{PRERELEASE_IDENTIFIER}(?:\.{PRERELEASE_IDENTIFIER})*)?"
    r"(?:\+incompatible)?",
)


class LinkageError(Exception):
    """The observed module identity does not prove the requested linkage."""


def go_output(arguments, directory, environment):
    command = ["go", *arguments]
    try:
        result = subprocess.run(
            command, cwd=directory, env=environment, text=True,
            capture_output=True, check=False, timeout=300,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LinkageError(f"{' '.join(command)} failed: {exc}") from exc
    if result.returncode:
        raise LinkageError(
            f"{' '.join(command)} exited {result.returncode}: "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )
    return result.stdout


def json_objects(output):
    """Go list emits consecutive JSON objects, rather than a JSON array."""
    decoder = json.JSONDecoder()
    objects = []
    remaining = output.strip()
    try:
        while remaining:
            value, end = decoder.raw_decode(remaining)
            if not isinstance(value, dict):
                raise LinkageError("Go output must contain JSON objects")
            objects.append(value)
            remaining = remaining[end:].lstrip()
    except ValueError as exc:
        raise LinkageError("Invalid JSON in Go output") from exc
    return objects


def one_object(output):
    objects = json_objects(output)
    if len(objects) != 1:
        raise LinkageError("Expected exactly one JSON object from Go")
    return objects[0]


def require(condition, message):
    if not condition:
        raise LinkageError(message)


def module_path(manifest):
    module = manifest.get("Module")
    require(isinstance(module, dict), "Go manifest Module must be a JSON object")
    return module.get("Path")


def has_no_replacement(module):
    # Absent/null/empty-list are the only empty forms Go emits.
    replacement = module.get("Replace")
    return replacement is None or replacement == []


def valid_checksum(value):
    if not isinstance(value, str) or not value.startswith("h1:"):
        return False
    encoded = value[3:]
    try:
        digest = base64.b64decode(encoded, validate=True)
    except ValueError:
        return False
    return len(digest) == 32 and base64.b64encode(digest).decode("ascii") == encoded


def verify_core_linkage(server_dir, expected_version=None, expected_revision=None):
    server_dir = Path(server_dir).resolve()
    originals = {}
    for name in ("go.mod", "go.sum"):
        try:
            originals[name] = (server_dir / name).read_bytes()
        except OSError as exc:
            raise LinkageError(f"Cannot read server/{name}: {exc}") from exc

    try:
        if expected_revision is not None:
            require(
                isinstance(expected_revision, str) and
                re.fullmatch(r"[0-9a-fA-F]{40}", expected_revision) is not None,
                "Expected revision must be an independently supplied full Git hash",
            )
            expected_revision = expected_revision.lower()
        if expected_version is not None:
            require(
                isinstance(expected_version, str) and
                MODULE_VERSION.fullmatch(expected_version) is not None,
                "Expected version must be an exact Go module version",
            )

        environment = {**os.environ, "GOWORK": "off", "GOFLAGS": "-mod=readonly"}
        with tempfile.TemporaryDirectory(prefix="server-core-linkage-") as temporary:
            resolver = Path(temporary).resolve()
            for name, content in originals.items():
                (resolver / name).write_bytes(content)
            try:
                settings = one_object(go_output(
                    ["env", "-json", "GOWORK", "GOMOD"], resolver, environment,
                ))
                require(settings.get("GOWORK") == "off", "Go workspace must be off")
                require(
                    isinstance(settings.get("GOMOD"), str) and
                    Path(settings["GOMOD"]).resolve() == resolver / "go.mod",
                    "Go must resolve the isolated server manifest",
                )
                manifest = one_object(go_output(
                    ["mod", "edit", "-json"], resolver, environment,
                ))
                require(
                    module_path(manifest) == SERVER_MODULE,
                    "Manifest must declare the separate server module",
                )
                require(has_no_replacement(manifest), "Server manifest must have no replacements")
                requirements = manifest.get("Require")
                require(
                    isinstance(requirements, list) and
                    all(isinstance(entry, dict) for entry in requirements),
                    "Go manifest Require must be a JSON array of objects",
                )
                declared = [entry for entry in requirements
                            if entry.get("Path") == CORE_MODULE]
                require(len(declared) == 1, "Server must declare exactly one canonical core dependency")
                version = declared[0].get("Version")
                require(
                    isinstance(version, str) and MODULE_VERSION.fullmatch(version) is not None,
                    "Declared core version must be an exact Go module version",
                )
                if expected_version is not None:
                    require(
                        version == expected_version,
                        f"Declared core {version} differs from expected {expected_version}",
                    )

                # Downloads may add go.sum entries, but only to this isolated copy.
                download = one_object(go_output(
                    ["mod", "download", "-json", f"{CORE_MODULE}@{version}"],
                    resolver, environment,
                ))
                require(not download.get("Error"), "Canonical core download returned an error")
                require(
                    download.get("Path") == CORE_MODULE and download.get("Version") == version,
                    "Downloaded core identity differs from the declared canonical dependency",
                )
                require(has_no_replacement(download), "Downloaded core must have no replacement")
                for field in ("Sum", "GoModSum"):
                    require(
                        valid_checksum(download.get(field)),
                        f"Canonical download is missing {field}",
                    )
                downloaded_mod = download.get("GoMod")
                require(
                    isinstance(downloaded_mod, str) and Path(downloaded_mod).is_file(),
                    "Canonical download is missing its resolved go.mod",
                )
                downloaded_manifest = one_object(go_output(
                    ["mod", "edit", "-json", downloaded_mod], resolver, environment,
                ))
                require(
                    module_path(downloaded_manifest) == CORE_MODULE,
                    "Downloaded source manifest must declare the canonical core module",
                )

                graph = json_objects(go_output(
                    ["list", "-m", "-mod=readonly", "-json", "all"], resolver, environment,
                ))
                require(graph, "Selected module graph is empty")
                for module in graph:
                    require(not module.get("Error"), "Selected module graph contains an error")
                    require(has_no_replacement(module), "Selected module graph must have no replacements")
                    require(
                        isinstance(module.get("Path"), str) and
                        isinstance(module.get("Main", False), bool),
                        "Selected module Path/Main fields have invalid JSON types",
                    )
                main_modules = [module for module in graph if module.get("Main")]
                require(
                    len(main_modules) == 1 and main_modules[0].get("Path") == SERVER_MODULE,
                    "Selected graph must have only the server as its main module",
                )
                selected = [module for module in graph if module.get("Path") == CORE_MODULE]
                require(len(selected) == 1, "Selected graph must contain exactly one canonical core")
                core = selected[0]
                require(not core.get("Main"), "Core must be a dependency, not a workspace main module")
                require(
                    core.get("Version") == version,
                    f"Selected core {core.get('Version')} differs from declared {version}",
                )
                for field in ("Sum", "GoModSum"):
                    require(
                        core.get(field) == download[field],
                        f"Selected core {field} differs from the canonical download",
                    )

                origin = download.get("Origin")
                if origin is None:
                    origin = {}
                require(isinstance(origin, dict), "Canonical download Origin must be a JSON object")
                require(
                    all(isinstance(origin[key], str) for key in ("VCS", "URL", "Hash")
                        if key in origin),
                    "Canonical download Origin identity fields must be strings",
                )
                if expected_revision is not None:
                    require(
                        origin.get("VCS") == "git" and origin.get("URL") == CANONICAL_ORIGIN,
                        "Canonical Git origin is missing or differs from the expected repository",
                    )
                    require(
                        origin.get("Hash") == expected_revision,
                        "Canonical origin revision is missing or differs from expected revision",
                    )

                return {
                    "status": "passed",
                    "scope": ("expected_revision" if expected_revision else
                              "expected_version" if expected_version else "declared_baseline_only"),
                    "limitation": ("Does not prove any intended new core revision without independent inputs, "
                                   "adjacent checkout linkage, or plugin ABI compatibility."),
                    "module": CORE_MODULE,
                    "declared_version": version,
                    "selected_version": core["Version"],
                    "expected_version": expected_version,
                    "expected_revision": expected_revision,
                    "sum": download["Sum"],
                    "go_mod_sum": download["GoModSum"],
                    "origin": {key: origin[key] for key in ("VCS", "URL", "Hash") if key in origin},
                    "workspace": "off",
                    "replacements": [],
                    "original_sha256": {name: hashlib.sha256(content).hexdigest()
                                        for name, content in originals.items()},
                }
            finally:
                try:
                    isolated_unchanged = (resolver / "go.mod").read_bytes() == originals["go.mod"]
                except OSError:
                    isolated_unchanged = False
                require(
                    isolated_unchanged,
                    "Go modified the isolated server manifest despite readonly resolution",
                )
    finally:
        for name, content in originals.items():
            try:
                unchanged = (server_dir / name).read_bytes() == content
            except OSError:
                unchanged = False
            require(unchanged, f"Original server/{name} changed during verification")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server-dir", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--expected-version", help="Independent exact canonical core version")
    parser.add_argument("--expected-revision", help="Independent full canonical Git origin revision")
    arguments = parser.parse_args(argv)
    try:
        receipt = verify_core_linkage(
            arguments.server_dir, arguments.expected_version, arguments.expected_revision,
        )
    except (LinkageError, OSError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(receipt, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
