### Fixed

- HepTracker (contract 0.2.0, a rules change) says that its groupings re-count the same cases and are never added
  to each other or to the Total, and warns if region rows ever hold anything but hepatitis B and C deaths, or risk
  rows anything but acute hepatitis A, B and C cases (the layout on 4 Dec 2026). Its caveats now say CDC publishes no
  interval, that reported cases are not all infections, and that region rows held deaths only on 4 Dec 2026.
- NSSP laboratory and emergency department sources: caveats say that some states have no laboratory percent at
  all, that a week with 0 tests has no percent and is not suppressed, and that county coverage differs by state and
  week (the lists read on 4 Dec 2026 are open questions in the contracts). The ED contract (0.1.1) says its one build
  number per load was observed, not checked; the lab contract (0.1.2) records as an open question that CDC states no
  completeness rule for the latest week.
