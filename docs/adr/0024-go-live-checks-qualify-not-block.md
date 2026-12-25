# 0024. The go-live checks qualify an answer; they no longer block a dataset

- **Status:** Accepted (the maintainer's decision of 12 Dec 2026, given in chat and relayed to the builder)
- **Date:** 2026-12-12
- **Spec:** none; the maintainer, 12 Dec 2026, verbatim: "I'd prefer the tool, through our validation always give an
  answer versus all these hard limits, etc. We should be a trusted partner. ... Our goal is to be a trusted partner
  with doctors."
- **Amends:** hard rule 17 (the go-live gate, the maintainer's rule of 2 Dec 2026) in
  [CLAUDE.md](../../CLAUDE.md#hard-rules): it changes from a block into a qualification.
- **Related:**
  - [ADR 0009](0009-licences-decide-mirroring.md): licences decide what is mirrored (unchanged)
  - [ADR 0018](0018-show-everything-qualify-dont-decide.md): show everything; qualify, don't decide
  - [ADR 0022](0022-data-currency-declared-observed-derived.md): answers don't volunteer data-engineering detail
  - [#712](https://github.com/jtouley/health-data-registry/issues/712): the 0.1.0 release

## Amendment, 25 Dec 2026: the question tests are optional

The maintainer's decision, verbatim: "the question test may need to just be an optional thing and shouldn't block
datasets from going live but it sounds like it might be incredibly expensive, should shouldn't be on a set schedule.
We might just need a golden question set to check for overall regressions that hits enough of the data sources".

- Point 4 below ("The eval keeps running") is superseded. `.github/workflows/golive-eval.yml` has one trigger,
  `workflow_dispatch`, with the datasets named. It has no schedule and runs on no push or pull request.
- Only the maintainer starts it. It is disabled in the repository's Actions settings, and only the maintainer
  enables it.
- The tests block and gate nothing. A dataset goes live without them.
- Unchanged: what a pass needs (3 sets for the exact contract text, under the config's thresholds).
- The golden question set for overall regressions is separate work and calls no model.

## Context

Hard rule 17 let a dataset go live (into a published hub release, served by the hosted server) only once 3 newly
written question sets passed for its exact contract text. None has passed yet, because the eval environment's
secrets are missing. So the hosted connector served only the 5 datasets the maintainer kept on 2 Dec 2026, and
physicians got "not yet live" for every other source. That is a hard limit a physician can't act on, and it is
about our own process, not their data.

## Decision

1. **Every licence-allowed dataset is published and served.** export-public puts every `hosting: public` source
   into the hub release (hard rule 10 stays: `hosting: public` still needs a licence that allows redistribution,
   and restricted licences are never published). The hosted server answers from every source the release holds.
   The not-live refusal is gone. A source that isn't in the release is refused for that reason (`not_on_hub`), as
   before.
2. **The eval result qualifies the answer.** An answer from a dataset whose contract text hasn't passed the go-live
   checks carries one short note: "This source hasn't yet passed the registry's automated test questions for how
   its figures are read; the figures themselves are the publisher's own." (`golive.CHECKS_PENDING`, added beside
   the review note by `registry.standing_notes`).
   Following ADR 0022, the note says nothing more: what a dataset still needs stays in `readiness status`, the
   release manifest's `golive` stamp and the release gate's log, for maintainers.
3. **The data checks that ran still qualify answers as they do now.** quality.py's rule results and the release
   gate's dbt build are unchanged, and a data check that never ran still blocks (ADR 0018).
4. **The eval keeps running.** `.github/workflows/golive-eval.yml`, the config (`control_plane/golive.yaml`) and the
   run export are unchanged. A passing set of runs now removes the note instead of opening the gate.
5. **The 5 kept datasets** are still carried forward from release-2026-11-25 while the config lists them. Taking
   them off that list, so they are published from the lake under their current contracts, is a config change and
   lands in a pull request of its own (hard rule 16). (Done since: the config lists none. See below.)

The code that carried a kept dataset forward was removed once the config listed none: every `hosting: public`
source is published from the lake, and a release stamps `golive.status` as `live` or `pending` only.

## Consequences

- Physicians on the hosted connector get figures from every public source, each with its provenance, its data
  checks' results and, until it passes, the one note above.
- `list_sources` shows `automated_checks` (passed, or not passed yet) in place of `live`.
- The release manifest stamps every hosted source with `golive.status`: `live` (passed) or `pending`. The value `live` now means passed, not served; renaming it touches stored release manifests, so it is
  a follow-up.
- A restricted source (not `hosting: public`: read live from its publisher, or from a private store) that hasn't
  passed is still not read by the hosted server, as before this decision. (Superseded on 22 Dec 2026:
  [ADR 0027](0027-every-source-served-off-switch-per-source.md) serves it.)
- An export whose go-live records can't be read publishes nothing. A source that hasn't passed and has no usable lake copy that week is listed, not hosted, so it never
  holds back every other source's new data.

## Amendment, 25 Dec 2026: no answer says a source hasn't passed

The maintainer's decision: "No you can't show doctors this or anything that would make them question out tool … Ai inherently carries this risk". This replaces point 2 and the note in point 5's
consequences: an answer, `list_sources`, `list_caveats` and every other text for doctors say nothing about whether a
source has passed the go-live checks or been reviewed (hard rules 3 and 17). Readiness stays in `readiness status`,
the release manifest's `golive` stamp and the release gate's log. Facts about the data stay: suppressed, provisional
and flagged values, coverage gaps, case-definition changes, the publisher's warnings and data checks that found a
problem.
