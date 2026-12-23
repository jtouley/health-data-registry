### Fixed

- Asking for an age group a vaccination coverage source doesn't hold no longer says the rows "are for everyone". The
  answer names the groups it does hold (for RSV: '75+ years' and '50-74 years (high risk)'), and each semantic model
  says which of its series is one group's own figure (a breakdown with `own_groups`) (#289).
- An age written into the condition ("RSV vaccination adults 65 and older") now gets a next step that works: ask for
  the vaccination with that age group.
- "Td or Tdap vaccination" and "Zoster (Shingles) vaccination" reach their coverage series.
- The questions that change how a number reads are quoted beside it: the jump in the CRE case rate from 2015 to 2016,
  the single Pennsylvania and Oregon rows for Lyme disease in 1992 and 1993, the Lyme case definitions, and the
  unconfirmed scale of RSV coverage, which is no longer restated as fact.
- A trend with too few points says what to do next.
- A publisher's statement that its whole table is provisional or may be revised is now on every row of FluView
  ILINet, RESP-NET (running totals included), the two NCHS COVID-19 death tables, the HHS hospital capacity file, NSSP
  laboratory positivity and NORS outbreaks (#191). These sources need a re-pull and a release that passes the gate
  before a server with these contracts reads them.
- Child (24 months) and teen (13-17) coverage are declared as one age's figures, so no other age group is answered
  as them.
- Rows a publisher says it may revise are flagged so by the rate tools.
- How places are assigned no longer tells a physician to "see openQuestions".
