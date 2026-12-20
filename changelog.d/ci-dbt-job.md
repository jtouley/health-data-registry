### Changed

- CI's dbt build on the fixtures now runs in a job of its own ("dbt build"), beside Checks instead of inside it, and
  its two bad-fixture scenarios run side by side. Checks (the hooks and the Projects kit) no longer waits for dbt, and
  dbt no longer shares four cores with the hooks. "CI result" requires both.
