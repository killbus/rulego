# Server core source verification

## Scope and trigger

The server is a separate Go module. Changes beside it do not establish which
core it selects. Verify its declared and effective dependency before testing or
building a server that uses a maintained fork. This command verifies source
linkage; native host, SDK, plugin ABI and runtime checks remain separate.

## Command

From the repository root:

```sh
python3 -B server/scripts/verify_core_linkage.py \
  --expected-source server/core-source.json
```

`--server-dir` selects the server module directory. `--expected-version` adds an
expectation for the original required core version. `--expected-revision` adds
an expectation for the effective Git revision and must agree with an explicit
source record. Without `--expected-source`, the verifier rejects replacements;
without independent expectations, it proves only the declared baseline.

## Source and output contracts

The expected source is independently acquired and committed in
`server/core-source.json`. Its JSON object has exactly six nonempty string
fields: `module`, `version`, `repository`, `revision`, `sum`, `goModSum`.
The module names a remote GitHub fork, the repository is its corresponding
HTTPS URL, the version is exact, the revision is a full lowercase Git hash,
and both checksums use canonical `h1:` encoding. A pseudo-version suffix must
agree with the full revision. Duplicate, missing and unknown fields fail.

The server keeps the original core import/require identity and declares one
unversioned-original replacement to that exact remote module/version. No
additional, local or non-core replacements, or second direct fork dependency,
are accepted. The selected original version must equal the declaration.
The effective `Replace` module/version/checksums must match the independently
downloaded source, whose module directive, Git origin and revision are checked.

The verifier resolves an isolated copy with `GOWORK=off` and
`GOFLAGS=-mod=readonly`. Original `go.mod` and `go.sum` remain unchanged.
Success returns JSON with separate declared/selected and effective identities,
checksums, origin and source expectations. Failure returns exit status 1 and
JSON describing the failed contract.

## Validation and errors

| Condition | Result |
| --- | --- |
| Exact complete fork record and selected mapping | `expected_fork_source` success |
| Incomplete/duplicate/unknown fields or invalid version/hash/checksum | Reject before accepting a source |
| Local, extra, non-core or version-specific original replacement | Reject manifest mapping |
| Selected original version differs from its declaration | Reject selected graph |
| Effective source, checksum, module directive or Git origin differs | Reject source linkage |
| Workspace main modules or manifest mutation | Reject resolution/integrity |

## Good, baseline and bad cases

Good: independently acquire a fork archive, commit its exact record and
replacement, then verify the actual selected source. Baseline: verify an
unreplaced declared dependency without claiming an intended newer revision.
Bad: copy adjacent source, assume it is compiled, or allow every replacement
because one intended fork is present.

## Required checks

Run the offline verifier behavior suite:

```sh
python3 -B -m unittest discover -s server/scripts \
  -p 'test_verify_core_linkage.py' -v
```

CI always supplies the committed source record, runs actual workspace-off,
readonly server tests with the required Go toolchain, and checks original
manifest integrity. Optional manual inputs add assertions and do not remove
the source gate. Fixture success is not actual server or ABI proof.

## Source identity versus package identity

Incorrect: an unchanged original core version is treated as proof that the
original archive is compiled. Correct: compare the associated effective
replacement and its checksums as well. Go reports replacement checksums inside
`Replace`; absent outer checksums do not imply missing effective identity.
