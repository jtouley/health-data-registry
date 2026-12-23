### Fixed

- `get_series` said no source reports "childhood vaccination", though CDC's survey of young children is loaded. A
  question about vaccination that names no vaccine now gets every coverage series of the ages it names, and
  "childhood MMR" is read as a question about the vaccine. A question naming a vaccine and an age group a series
  doesn't cover still gets the figure, with a note of the ages it is of (#204).
