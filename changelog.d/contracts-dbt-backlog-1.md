### Changed

- Generated columns say what they mean in plain words (#157), and a check's description is no longer cut after an
  abbreviation (#202).
- Every review queue declares its key, checked by dbt (#155).
- A column with a closed list of values is checked against it; a new value is a warning (#193).
- NNDSS's named series are defined once, as its templates bound to a label (#31). Answers are unchanged.
