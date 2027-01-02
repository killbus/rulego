#!/usr/bin/env python3
"""Verify the separate server module's original and effective core without builds.

Without independent expected inputs, this proves only the declared dependency.
It does not prove linkage to an adjacent core checkout or any plugin ABI.
Go resolves in a temporary manifest copy; the original go.mod/go.sum stay intact.
An explicit expected-source record permits only its exact remote core mapping.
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
SOURCE_FIELDS = {"module", "version", "repository", "revision", "sum", "goModSum"}
GITHUB_MODULE = re.compile(r"github\.com/[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9][A-Za-z0-9._-]*")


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


def validate_expected_source(source):
    require(
        isinstance(source, dict) and set(source) == SOURCE_FIELDS,
        "Expected source must contain exactly module/version/repository/revision/sum/goModSum",
    )
    require(
        all(isinstance(value, str) and value for value in source.values()),
        "Expected source fields must be nonempty strings",
    )
    require(
        GITHUB_MODULE.fullmatch(source["module"]) is not None and
        source["module"] != CORE_MODULE and
        source["repository"] == "https://" + source["module"],
        "Expected source must name an exact remote GitHub fork repository and module",
    )
    require(
        MODULE_VERSION.fullmatch(source["version"]) is not None,
        "Expected source version must be an exact Go module version",
    )
    require(
        re.fullmatch(r"[0-9a-f]{40}", source["revision"]) is not None,
        "Expected source revision must be a full lowercase Git hash",
    )
    pseudo_revision = re.search(r"-[0-9]{14}-([0-9a-f]{12})(?:\+incompatible)?$", source["version"])
    if pseudo_revision:
        require(
            source["revision"].startswith(pseudo_revision[1]),
            "Expected source pseudo-version differs from its full revision",
        )
    for field in ("sum", "goModSum"):
        require(valid_checksum(source[field]), f"Expected source {field} must be a canonical h1 checksum")
    return source.copy()


def load_expected_source(path):
    def unique_fields(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, f"Expected source repeats field {key}")
            result[key] = value
        return result

    try:
        source = json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
    except (OSError, ValueError) as exc:
        raise LinkageError(f"Cannot read expected source JSON: {exc}") from exc
    return validate_expected_source(source)


def verify_manifest_replacement(manifest, source):
    replacements = manifest.get("Replace")
    require(
        isinstance(replacements, list) and len(replacements) == 1 and
        isinstance(replacements[0], dict),
        "Server manifest must have exactly one expected remote core replacement",
    )
    replacement = replacements[0]
    old, new = replacement.get("Old"), replacement.get("New")
    require(
        isinstance(old, dict) and old.get("Path") == CORE_MODULE and
        old.get("Version", "") == "" and
        isinstance(new, dict) and new.get("Path") == source["module"] and
        new.get("Version") == source["version"],
        "Manifest replacement must map only the unversioned canonical core to the expected remote source",
    )


def verify_core_linkage(server_dir, expected_version=None, expected_revision=None, expected_source=None):
    server_dir = Path(server_dir).resolve()
    originals = {}
    for name in ("go.mod", "go.sum"):
        try:
            originals[name] = (server_dir / name).read_bytes()
        except OSError as exc:
            raise LinkageError(f"Cannot read server/{name}: {exc}") from exc

    try:
        if expected_source is not None:
            expected_source = validate_expected_source(expected_source)
        if expected_revision is not None:
            require(
                isinstance(expected_revision, str) and
                re.fullmatch(r"[0-9a-fA-F]{40}", expected_revision) is not None,
                "Expected revision must be an independently supplied full Git hash",
            )
            expected_revision = expected_revision.lower()
            if expected_source is not None:
                require(
                    expected_revision == expected_source["revision"],
                    "Expected revision differs from expected source revision",
                )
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
                if expected_source is None:
                    require(has_no_replacement(manifest), "Server manifest must have no replacements")
                else:
                    verify_manifest_replacement(manifest, expected_source)
                requirements = manifest.get("Require")
                require(
                    isinstance(requirements, list) and
                    all(isinstance(entry, dict) for entry in requirements),
                    "Go manifest Require must be a JSON array of objects",
                )
                declared = [entry for entry in requirements
                            if entry.get("Path") == CORE_MODULE]
                require(len(declared) == 1, "Server must declare exactly one canonical core dependency")
                if expected_source is not None:
                    require(
                        not any(entry.get("Path") == expected_source["module"] for entry in requirements),
                        "Server must not declare the fork as a second direct core dependency",
                    )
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
                source_module = expected_source["module"] if expected_source else CORE_MODULE
                source_version = expected_source["version"] if expected_source else version
                download = one_object(go_output(
                    ["mod", "download", "-json", f"{source_module}@{source_version}"],
                    resolver, environment,
                ))
                require(not download.get("Error"), "Core source download returned an error")
                require(
                    download.get("Path") == source_module and download.get("Version") == source_version,
                    "Downloaded core identity differs from the expected source or declared dependency",
                )
                require(has_no_replacement(download), "Downloaded core must have no replacement")
                for field in ("Sum", "GoModSum"):
                    require(
                        valid_checksum(download.get(field)),
                        f"Canonical download is missing {field}",
                    )
                    if expected_source is not None:
                        expected_field = "sum" if field == "Sum" else "goModSum"
                        require(
                            download[field] == expected_source[expected_field],
                            f"Downloaded core {field} differs from expected source",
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
                    if expected_source is None or module.get("Path") != CORE_MODULE:
                        require(has_no_replacement(module), "Selected module graph must have no replacements outside the expected core")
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
                effective = core
                if expected_source is not None:
                    require(
                        not any(module.get("Path") == source_module for module in graph),
                        "Selected graph must not contain a second fork core module",
                    )
                    effective = core.get("Replace")
                    require(
                        isinstance(effective, dict) and effective.get("Path") == source_module and
                        effective.get("Version") == source_version and
                        has_no_replacement(effective) and not effective.get("Error") and
                        effective.get("Main", False) is False,
                        "Selected core replacement differs from the expected remote source",
                    )
                for field in ("Sum", "GoModSum"):
                    require(
                        effective.get(field) == download[field],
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
                source_revision = expected_source["revision"] if expected_source else expected_revision
                if source_revision is not None:
                    source_repository = expected_source["repository"] if expected_source else CANONICAL_ORIGIN
                    require(
                        origin.get("VCS") == "git" and origin.get("URL") == source_repository,
                        "Canonical Git origin is missing or differs from the expected repository",
                    )
                    require(
                        origin.get("Hash") == source_revision,
                        "Canonical origin revision is missing or differs from expected revision",
                    )

                return {
                    "status": "passed",
                    "scope": ("expected_fork_source" if expected_source else
                              "expected_revision" if expected_revision else
                              "expected_version" if expected_version else "declared_baseline_only"),
                    "limitation": ("Does not prove any intended new core revision without independent inputs, "
                                   "adjacent checkout linkage, or plugin ABI compatibility."),
                    "module": CORE_MODULE,
                    "declared_version": version,
                    "selected_version": core["Version"],
                    "expected_version": expected_version,
                    "expected_revision": expected_revision,
                    "expected_source": expected_source,
                    "effective_module": source_module,
                    "effective_version": source_version,
                    "sum": download["Sum"],
                    "go_mod_sum": download["GoModSum"],
                    "origin": {key: origin[key] for key in ("VCS", "URL", "Hash") if key in origin},
                    "workspace": "off",
                    "replacements": ([{"original_module": CORE_MODULE,
                                       "module": source_module, "version": source_version}]
                                     if expected_source else []),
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
    parser.add_argument("--expected-revision", help="Independent full effective core Git origin revision")
    parser.add_argument("--expected-source", type=Path, help="Independent complete remote fork source JSON")
    arguments = parser.parse_args(argv)
    try:
        receipt = verify_core_linkage(
            arguments.server_dir, arguments.expected_version, arguments.expected_revision,
            load_expected_source(arguments.expected_source) if arguments.expected_source is not None else None,
        )
    except (LinkageError, OSError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(receipt, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
