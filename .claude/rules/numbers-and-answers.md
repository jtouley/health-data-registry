---
paths:
  - "src/health_data_registry/{tools,analysis,published,server,hosted,helpers,query,revisions,worksheet,publisher_advice,data_findings,quality,release_gate,decisions,golive,store,publication,format_choice,webpages}.py"
  - "contracts/**"
  - "semantic/**"
  - "README.md"
  - "docs/tools.md"
  - "docs/data-conventions.md"
  - "docs/setup.md"
  - "docs/site.yaml"
---

# Numbers, answers and review

Full text of these hard rules; CLAUDE.md, "Hard rules", has the short forms.

## Rule 1

1. **Facts that change a number** ([ADR 0007](../../docs/adr/0007-odcs-contracts-and-semantic-models.md), carried over
   from the rules that ADR 0007 lists as "ADR017"; that label is not
   [ADR 0017](../../docs/adr/0017-immutable-raw-reproducible-builds.md)). A fact that changes a number comes
   only from the publisher's own codebook, an exact structural fact, or a maintainer's reviewed declaration.
   Anything else is an open question in the contract, never a guess.

## Rule 2

2. **Show everything; qualify, don't decide** ([ADR 0018](../../docs/adr/0018-show-everything-qualify-dont-decide.md),
   the maintainer's decision of 27 Nov 2026; it replaces the aggregation rule from ADR 0007). The ADR has the
   examples; the clinician's copy is
   [docs/data-conventions.md](../../docs/data-conventions.md#show-everything-qualify-dont-decide).
   - Every row the publisher sent is returned with its flag and what it means (`-` is never turned into 0).
     Published uncertainty ranges are always returned. Gaps are data a researcher can ask for
     ([#223](https://github.com/jtouley/health-data-registry/issues/223)).
   - Any figure we compute is computed when asked. Where a contract rule, a data check's result or a recorded
     finding says it may mislead, the answer says so in plain words, cites that source
     ([#225](https://github.com/jtouley/health-data-registry/issues/225)) and, where there is one, puts the figure
     without that problem beside it, described by what it is, never as the safer or right one (ADR 0004).
   - How current the data is, the one narrowing (the maintainer's decision of 12 Dec 2026,
     [ADR 0022](../../docs/adr/0022-data-currency-declared-observed-derived.md) section 4): an answer never volunteers
     that a copy is overdue, wasn't refreshed or failed to update. Asked how current the data is or when the latest
     data is out, it says "the registry's copy runs through <period>; <publisher> has published data through
     <period>", the second date only where the publisher's own page, listing or API metadata states it, never
     guessed, and nothing about fetch failures or check names; those details are in `describe_dataset` and
     `get_provenance`.
   - One thing still blocks: a data check that never ran
     ([#222](https://github.com/jtouley/health-data-registry/issues/222)). That is about our own honesty, not
     deciding for physicians.
   - Binding now for new code and for any refusal or dropped row a PR's own change touches. Code that already
     refuses sums and rates or leaves total rows out moves in
     [#226](https://github.com/jtouley/health-data-registry/issues/226), and code that holds back a copy after a
     failed check moves in [#243](https://github.com/jtouley/health-data-registry/issues/243); a PR is not wrong
     for leaving that code untouched. Comments and tests citing "hard rule 2" for a refusal mean the old rule.

## Rule 3

3. **Review.** Contracts and semantic models may be drafted by inference or a model, but merge only after a
   maintainer reviews them. A review is an owner decision, recorded per contract text with
   `health-data-registry decide review` (decisions.py); until one is in force the contract is held as a draft,
   and a catalog entry that claims a review the decisions don't record fails `validate` and CI. Decisions are the maintainer's: agents never run `decide`, a change to
   `control_plane/owner_decisions/` lands in a PR that changes nothing else, and only the maintainer approves it.
   Going live needs neither the question tests nor `decide review`.
   Amended 25 Dec 2026 (the maintainer's decision: "No you can't show doctors this or anything that would make them question out tool … Ai inherently carries this risk"): no answer, tool text or
   document for doctors states a source's review or test status; only maintainer views (`validate`, `readiness`,
   the control plane) do. `tests/test_no_self_doubt.py` checks it.
   A metadata-only contract change needs no owner compatibility decision (the maintainer's decision of 20 Dec 2026,
   relayed in the lead session session_01TipAHLZan3wdSdyhFTcNzr;
   [ADR 0026](../../docs/adr/0026-metadata-changes-need-no-decision.md)): a release built with the earlier text is read
   when every changed path is metadata, computed at load from the earlier text kept in `contracts/_history`, never
   from a label, and failing closed on anything else. Rules, terms and schema changes still need a rebuilt release.

## Rule 8

8. **Provenance on every result:** source URL, `retrieved_at`, sha256 of the raw bytes, dataset version
   ([ADR 0003](../../docs/adr/0003-provenance-on-every-result.md)).

## Rule 12

12. **Built for clinicians** ([ADR 0012](../../docs/adr/0012-built-for-clinicians.md)). Tool descriptions, helpers and
    every refusal are in plain clinical words with a next step: never a stack trace, an HTTP code or a bare
    exception. Every step a clinician takes has a helper; change helper text only in `helpers.py`, then
    `make docs` (a test fails if `docs/helpers.md` drifts). The main path in the README never needs a terminal.
