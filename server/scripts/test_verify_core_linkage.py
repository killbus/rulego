"""Offline behavior tests; no Go toolchain, network or compilation required."""

import base64
import copy
import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import verify_core_linkage as linkage


class CoreLinkageTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.server = Path(self.temporary.name) / "server"
        self.server.mkdir()
        self.originals = {
            "go.mod": b"module github.com/rulego/rulego/server\n\ngo 1.26.0\n\nrequire github.com/rulego/rulego v1.0.1\n",
            "go.sum": b"original server sums\n",
        }
        for name, content in self.originals.items():
            (self.server / name).write_bytes(content)
        self.version = "v1.0.1"
        self.revision = "1" * 40
        self.manifest = {
            "Module": {"Path": linkage.SERVER_MODULE},
            "Require": [{"Path": linkage.CORE_MODULE, "Version": self.version}],
            "Replace": None,
        }
        self.download = {
            "Path": linkage.CORE_MODULE, "Version": self.version,
            "Sum": "h1:" + base64.b64encode(hashlib.sha256(b"zip").digest()).decode(),
            "GoModSum": "h1:" + base64.b64encode(hashlib.sha256(b"mod").digest()).decode(),
            "Origin": {"VCS": "git", "URL": linkage.CANONICAL_ORIGIN,
                       "Hash": self.revision},
        }
        self.graph = [
            {"Path": linkage.SERVER_MODULE, "Main": True},
            {key: self.download[key] for key in ("Path", "Version", "Sum", "GoModSum")},
        ]
        self.commands = []
        self.fail_command = None
        self.mutate_manifest = False
        self.workspace = "off"
        self.downloaded_module = linkage.CORE_MODULE
        self.generated_mod = None
        self.mock_go = patch.object(linkage.subprocess, "run", side_effect=self.stub_go).start()
        self.addCleanup(patch.stopall)
        self.addCleanup(self.assert_originals_unchanged)

    def assert_originals_unchanged(self):
        for name, content in self.originals.items():
            self.assertEqual((self.server / name).read_bytes(), content)

    def stub_go(self, command, *, cwd, env, **options):
        self.commands.append(command)
        resolver = Path(cwd)
        self.assertNotEqual(resolver, self.server.resolve())
        self.assertEqual(env["GOWORK"], "off")
        self.assertEqual(env["GOFLAGS"], "-mod=readonly")
        self.assertTrue(options["capture_output"])
        self.assertTrue(options["text"])
        self.assertFalse(options["check"])
        self.assertEqual(options["timeout"], 300)
        if command[1] == "env":
            result = {"GOWORK": self.workspace, "GOMOD": str(resolver / "go.mod")}
        elif command[1:3] == ["mod", "edit"]:
            result = (self.manifest if len(command) == 4 else
                      {"Module": {"Path": self.downloaded_module}})
        elif command[1:3] == ["mod", "download"]:
            # Simulate go mod download mutating sums before success OR failure.
            (resolver / "go.sum").write_bytes(b"downloaded sums\n")
            if self.mutate_manifest:
                (resolver / "go.mod").write_bytes(b"unwanted manifest rewrite\n")
            if "GoMod" not in self.download or self.download["GoMod"] == self.generated_mod:
                downloaded_mod = resolver / "core.go.mod"
                downloaded_mod.write_text("module " + self.downloaded_module + "\n")
                self.generated_mod = str(downloaded_mod)
                self.download["GoMod"] = self.generated_mod
            result = self.download
        elif command[1] == "list":
            self.assertIn("-mod=readonly", command)
            result = self.graph
        else:
            self.fail(f"Unexpected Go command: {command}")
        if command[1:3] == self.fail_command:
            return subprocess.CompletedProcess(command, 1, "", "stub resolution failure")
        output = ("\n".join(json.dumps(item) for item in result)
                  if isinstance(result, list) else json.dumps(result))
        return subprocess.CompletedProcess(command, 0, output, "")

    def verify(self, **expected):
        return linkage.verify_core_linkage(self.server, **expected)

    def test_declared_baseline_has_real_download_sums_and_no_new_revision_claim(self):
        with patch.dict(os.environ, {"GOWORK": "/unwanted/go.work", "GOFLAGS": "-mod=mod"}):
            receipt = self.verify()
        self.assertEqual(receipt["scope"], "declared_baseline_only")
        self.assertEqual(receipt["selected_version"], self.version)
        self.assertIsNone(receipt["expected_revision"])
        self.assertEqual(receipt["sum"], self.download["Sum"])
        self.assertIn("ABI", receipt["limitation"])
        self.assertEqual(receipt["original_sha256"], {
            name: hashlib.sha256(content).hexdigest() for name, content in self.originals.items()
        })
        self.assertEqual(len(self.commands), 5)

    def test_independent_expected_version_and_revision(self):
        receipt = self.verify(expected_version=self.version, expected_revision=self.revision)
        self.assertEqual(receipt["scope"], "expected_revision")
        self.assertEqual(receipt["origin"]["Hash"], self.revision)

    def test_expected_version_alone_proves_only_that_version(self):
        self.download.pop("Origin")
        self.assertEqual(self.verify(expected_version=self.version)["scope"], "expected_version")

    def test_mvs_upgrade_cannot_satisfy_wrong_declared_or_expected_version(self):
        self.graph[1]["Version"] = "v1.1.0"
        with self.assertRaisesRegex(linkage.LinkageError, "Selected core.*differs from declared"):
            self.verify(expected_version=self.version)
        with self.assertRaisesRegex(linkage.LinkageError, "Declared core.*differs from expected"):
            self.verify(expected_version="v1.1.0")

    def test_manifest_replacement_is_rejected_before_download(self):
        self.manifest["Replace"] = [{"Old": {"Path": linkage.CORE_MODULE},
                                     "New": {"Path": "../../rulego"}}]
        with self.assertRaisesRegex(linkage.LinkageError, "manifest must have no replacements"):
            self.verify()
        self.assertEqual(len(self.commands), 2)

    def test_any_selected_replacement_is_rejected(self):
        for replacement in ({"Path": "../../rulego"},
                            {"Path": "github.com/fork/core", "Version": "v1.0.1"}):
            with self.subTest(replacement=replacement):
                self.graph.append({"Path": "example.com/indirect", "Replace": replacement})
                with self.assertRaisesRegex(linkage.LinkageError, "graph must have no replacements"):
                    self.verify()
                self.graph.pop()

    def test_missing_wrong_or_fork_origin_cannot_prove_expected_revision(self):
        for origin in (None, {}, {"VCS": "git", "URL": linkage.CANONICAL_ORIGIN},
                       {"VCS": "git", "URL": linkage.CANONICAL_ORIGIN, "Hash": "2" * 40},
                       {"VCS": "git", "URL": "https://github.com/fork/rulego", "Hash": self.revision}):
            with self.subTest(origin=origin):
                self.download["Origin"] = origin
                with self.assertRaisesRegex(linkage.LinkageError, "Canonical.*origin"):
                    self.verify(expected_revision=self.revision)

    def test_version_suffix_does_not_replace_actual_origin_proof(self):
        version = "v1.0.2-0.20260101000000-111111111111"
        self.manifest["Require"][0]["Version"] = version
        self.download["Version"] = version
        self.graph[1]["Version"] = version
        self.download.pop("Origin")
        with self.assertRaisesRegex(linkage.LinkageError, "Canonical Git origin is missing"):
            self.verify(expected_revision=self.revision)

    def test_download_identity_and_sums_are_required(self):
        original = copy.deepcopy(self.download)
        for field, value in (("Path", "github.com/fork/core"), ("Version", "v1.1.0"),
                             ("Sum", None), ("Sum", "h1:"), ("GoModSum", None),
                             ("GoMod", "missing-file.mod"), ("Error", "unknown revision")):
            with self.subTest(field=field):
                self.download = {**original, field: value}
                with self.assertRaises(linkage.LinkageError):
                    self.verify()

    def test_downloaded_source_module_must_be_canonical(self):
        self.downloaded_module = "github.com/fork/core"
        with self.assertRaisesRegex(linkage.LinkageError, "Downloaded source manifest"):
            self.verify()

    def test_selected_sums_must_match_download(self):
        for field in ("Sum", "GoModSum"):
            with self.subTest(field=field):
                original = self.graph[1].pop(field)
                with self.assertRaisesRegex(linkage.LinkageError, field + " differs"):
                    self.verify()
                self.graph[1][field] = original

    def test_missing_duplicate_and_workspace_main_core_are_rejected(self):
        original = copy.deepcopy(self.graph)
        for graph in (original[:1], original + [original[1]],
                      [original[0], {**original[1], "Main": True}]):
            with self.subTest(graph=graph):
                self.graph = graph
                with self.assertRaises(linkage.LinkageError):
                    self.verify()

    def test_workspace_off_is_observed_not_only_requested(self):
        self.workspace = "/unexpected/go.work"
        with self.assertRaisesRegex(linkage.LinkageError, "workspace must be off"):
            self.verify()

    def test_download_failure_keeps_original_manifest_and_sums(self):
        self.fail_command = ["mod", "download"]
        with self.assertRaisesRegex(linkage.LinkageError, "stub resolution failure"):
            self.verify()

    def test_isolated_manifest_mutation_is_rejected_and_originals_stay_intact(self):
        self.mutate_manifest = True
        with self.assertRaisesRegex(linkage.LinkageError, "modified the isolated server manifest"):
            self.verify()

    def test_original_mutation_is_detected_on_success_and_failure(self):
        for name in self.originals:
            for fail in (False, True):
                with self.subTest(name=name, fail=fail):
                    self.fail_command = ["mod", "download"] if fail else None

                    def mutate_original(command, *, fixture_name=name, **options):
                        if command[1:3] == ["mod", "download"]:
                            (self.server / fixture_name).write_bytes(b"concurrent original change\n")
                        return self.stub_go(command, **options)

                    try:
                        with (patch.object(linkage.subprocess, "run", side_effect=mutate_original),
                              self.assertRaisesRegex(linkage.LinkageError, "Original server/.*changed")):
                            self.verify()
                    finally:
                        # Restore only this test fixture, never product files.
                        (self.server / name).write_bytes(self.originals[name])

    def test_short_expected_revision_is_not_accepted(self):
        with self.assertRaisesRegex(linkage.LinkageError, "full Git hash"):
            self.verify(expected_revision="111111111111")
        self.mock_go.assert_not_called()


    def test_noncanonical_expected_versions_fail_before_go_runs(self):
        for version in ("v01.0.1", "v1.00.1", "v1.0.01", "v1.0.1-01",
                        "v1.0.1-a..b", "v1.0.1+metadata", "latest", "", 123):
            with (self.subTest(version=version),
                  self.assertRaisesRegex(linkage.LinkageError, "exact Go module version")):
                self.verify(expected_version=version)
        self.mock_go.assert_not_called()

    def test_canonical_expected_versions_are_supported(self):
        for version in ("v1.0.1", "v1.0.1-rc.1", "v2.0.0+incompatible",
                        "v1.0.2-0.20260101000000-111111111111"):
            with self.subTest(version=version):
                self.manifest["Require"][0]["Version"] = version
                self.download["Version"] = version
                self.graph[1]["Version"] = version
                self.assertEqual(self.verify(expected_version=version)["expected_version"], version)

    def test_expected_revision_is_normalized_and_requires_a_string(self):
        self.download["Origin"]["Hash"] = "a" * 40
        self.assertEqual(self.verify(expected_revision="A" * 40)["expected_revision"], "a" * 40)
        with self.assertRaisesRegex(linkage.LinkageError, "full Git hash"):
            self.verify(expected_revision=123)

    def test_malformed_manifest_fields_fail_closed(self):
        manifest = copy.deepcopy(self.manifest)
        for field, value in (("Module", None), ("Module", []),
                             ("Require", None), ("Require", {}), ("Require", [None]),
                             ("Replace", ""), ("Replace", {})):
            with self.subTest(field=field, value=value):
                self.manifest = {**manifest, field: value}
                with self.assertRaises(linkage.LinkageError):
                    self.verify()

    def test_malformed_origin_fields_fail_closed_even_for_baseline(self):
        for origin in ([], "Hash", {"Hash": None}, {"URL": []}, {"VCS": 1}):
            with self.subTest(origin=origin):
                self.download["Origin"] = origin
                with self.assertRaisesRegex(linkage.LinkageError, "Origin"):
                    self.verify()

    def test_noncanonical_checksum_encoding_is_rejected(self):
        # A 32-byte base64 value has two zero padding bits in its last character.
        self.download["Sum"] = "h1:" + "A" * 42 + "B="
        with self.assertRaisesRegex(linkage.LinkageError, "Sum"):
            self.verify()

    def test_malformed_graph_fields_fail_closed(self):
        for extra in ({"Path": 1}, {"Path": "example.com/other", "Main": "false"},
                      {"Path": "example.com/other", "Replace": {}}):
            with self.subTest(extra=extra):
                self.graph.append(extra)
                try:
                    with self.assertRaises(linkage.LinkageError):
                        self.verify()
                finally:
                    self.graph.pop()

    def test_go_json_stream_requires_complete_objects(self):
        self.assertEqual(linkage.json_objects(' \n {"Path":"one"} {"Path":"two"} \n'),
                         [{"Path": "one"}, {"Path": "two"}])
        for output in ("[]", "null", "1", '{"Path":"one"}truncated', '{"Path":'):
            with self.subTest(output=output), self.assertRaises(linkage.LinkageError):
                linkage.json_objects(output)
        for output in ("", "{}{}"):
            with (self.subTest(output=output),
                  self.assertRaisesRegex(linkage.LinkageError, "exactly one")):
                linkage.one_object(output)

    def test_subprocess_launch_and_timeout_errors_are_structured(self):
        for error in (OSError("Go unavailable"), subprocess.TimeoutExpired(["go"], 300)):
            with (self.subTest(error=error),
                  patch.object(linkage.subprocess, "run", side_effect=error),
                  self.assertRaises(linkage.LinkageError)):
                self.verify()

    def test_cli_reports_malformed_origin_as_json_failure(self):
        self.download["Origin"] = "Hash"
        output = io.StringIO()
        with patch.object(linkage.sys, "stderr", output):
            self.assertEqual(linkage.main(["--server-dir", str(self.server)]), 1)
        receipt = json.loads(output.getvalue())
        self.assertEqual(receipt["status"], "failed")
        self.assertIn("Origin", receipt["error"])


if __name__ == "__main__":
    unittest.main()
