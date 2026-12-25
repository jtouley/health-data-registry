### Fixed

- The lower end of an exact 95% interval was too high for large counts (by 0.3 at 250,000 cases, by 990 at 10
  million), in crude rates and age-adjusted rates. It is now right at any count.
- A percent change's interval is worked out from the unrounded ratio bounds.
