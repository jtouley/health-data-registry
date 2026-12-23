### Added

- MDHHS's Annual Review of STI Trends tables: chlamydia, gonorrhea, primary and secondary syphilis and latent
  syphilis diagnoses in Michigan each year, with MDHHS's own rates, by age, race and sex, and by local health
  department, and syphilis counts by exposure group. The 2016-2025 edition answers by default; the 2015-2024 edition
  is a source of its own, never mixed with it.

### Changed

- When you ask for one place by sex, race or age, `suggest_datasets` now says a source can't split its figures that
  way even if a source for some other state could.
- `compare_rates` on a split these tables print only as joined groups (race by sex) now names the groups to ask for.
- Figures from a private PDF now show every note that goes with them, such as the counties a district health
  department serves.
- An earlier edition's "ask for ..." note now names a question that works (STI and HIV trends).
