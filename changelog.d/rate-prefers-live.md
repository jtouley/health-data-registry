### Fixed

- On the hosted server, `get_rate`, `compare_rates` and the other analysis tools answer from a live source when
  one holds the figures. Before, a matching source that isn't live yet (NNDSS annual tables) made the whole answer
  a refusal, even for US legionellosis 2023, which NNDSS weekly answers (2.034 per 100,000). The source that isn't
  live is named beside the answer, marked not yet live. A question that only sources not yet live could answer is
  still refused.
