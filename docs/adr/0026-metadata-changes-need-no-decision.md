# 0026. Metadata-only contract changes need no owner decision

- **Status:** Accepted (the maintainer's decision of 20 Dec 2026, given directly in the lead session,
  session_01TipAHLZan3wdSdyhFTcNzr, and relayed to the builder)
- **Date:** 2026-12-20
- **Spec:** none; the maintainer, 20 Dec 2026, verbatim: "make metadata changes need no decision".
- **Amends:** hard rule 3 in [CLAUDE.md](../../CLAUDE.md#hard-rules), and the compatibility decisions of
  [ADR 0017](0017-immutable-raw-reproducible-builds.md) (decisions.py): a compatibility decision is no longer needed
  for a metadata-only change. It is still needed, and still refused, for anything else.
- **Related:** [#999](https://github.com/jtouley/health-data-registry/pull/999) (this change), #950 (gbdScope is
  metadata), #913 (the three bumps that prompted it), `contracts/_change_classes.yaml`.

## Context

A hub release and a lake manifest record the contract version and sha256 they were built with. The server reads
one built with another text only when a maintainer's compatibility decision names that exact earlier text. Since
only metadata changes may be decided compatible, every metadata-only bump (descriptions, caveats, citations, a
qualifier such as gbdScope) stopped hosted reads until the maintainer recorded a decision in a pull request of its
own, or a rebuilt release passed the gate. That is a step with no judgement left in it: the change class is
already computed from the two texts, and only one class is ever accepted.

## Decision

1. **A metadata-only change needs no decision.** When every path that differs between the text a release or
   snapshot was built with and the installed text is in a compatible change class (`contracts/_change_classes.yaml`;
   only `metadata` is compatible), the server, the hub read path and the lake read path read it as they read the
   same version. Rules, terms and schema changes still need a release built with the new text, exactly as before; a
   compatibility decision still covers only metadata, and is now never needed.
2. **Computed, never trusted from a label.** The hosted server has no git, so the earlier texts ship with the
   package in `contracts/_history/<contract id>/<version>-<sha256>.yaml`, byte for
   byte. At load (`contract_history.py`, `Dataset.metadata_from`) each is checked: its sha256 must match its name,
   its id and version must match, its version must be lower, and the diff to the installed contract is classified
   path by path with the same config and code as `make contract-versions`. Anything else fails closed: an
   unclassified path (the default class is schema), an unreadable or mismatched file, a missing file, a config that
   can't be read, a release that records no sha256.

   A hub release also carries each hosted source's contract text beside its data (`<source>/contract.odcs.yaml`,
   added for [#1000](https://github.com/jtouley/health-data-registry/issues/1000)). When the package keeps no such
   text, the hub read path classifies the release's copy with the same code, only if its sha256 is the one the
   release manifest records for the source's contract, and fails closed otherwise. This trusts nothing new: a
   release that claims the installed version is already read without any text, so a tampered copy gains nothing.
   A release made before this has no copy, so `contracts/_history` is still kept.
3. **The history can't go missing.** `make contract-versions` fails a metadata-only bump that doesn't add the
   merge base's exact text to `contracts/_history`, and fails any edit or removal of a file there. It no longer
   prints the `decide compatibility` command for a metadata-only change.
4. **Provenance and logs.** Answers still name the contract version the release was built with. The server logs,
   once per process and dataset, that it read an earlier text without a decision, with the dataset id and both
   versions only, never a request's content.
5. **Unchanged.** The go-live checks (hard rule 17) are keyed to the exact contract text, so a metadata-only change
   still asks for new question sets (no answer says so, ADR 0024's amendment of 25 Dec 2026); that qualifies
   an answer and blocks nothing (ADR 0024). The release gate, validate and dbt's reading of the owner-decision
   export compare no contract texts and are unchanged. Review decisions (`decide review`) are unchanged.

## Consequences

- A metadata-only contract change lands in one pull request and keeps hosted reads going; the maintainer reviews
  that pull request as before.
- `contracts/_history` grows by one small text per metadata-only bump. A file there that no longer classifies as
  metadata against the installed contract (a later schema change) is simply not read.
- A mistake in `_change_classes.yaml` that files an answer-changing path as metadata now takes effect without a
  decision. That file changes only in a pull request of its own, for the maintainer to approve (hard rule 16).

## Amendment: private stores (#1273)

A partition of a private store of records is read by the same rule (`hub.stored_contract_compatible`: decision 1
above, applied to a third kind of stored copy). Its manifest now records the contract's sha256. A partition written
before that records only a version, so it is read only when every text of that version kept in `contracts/_history`
is read, and at least one is kept.
