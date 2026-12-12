### Fixed

- The conference abstract tags no longer read everyday words as acronyms: "state of the art", "bowel prep" or "a
  pep talk" no longer tag an abstract as HIV or HIV prevention, "40 TB of data" no longer tags it as tuberculosis,
  and a title set all in capitals no longer tags one from these words. ART, PrEP, PEP, TB and STI written in
  capitals in ordinary text still do. An abstract that writes "art" or "prep" in lower case for the drugs ("same-day
  prep initiation") now loses that tag unless it also says HIV, antiretroviral or pre-exposure prophylaxis.
  Stored abstracts take the corrected tags at their next harvest, so until then a search still finds them by
  their old tags; a search's own words ("art") still match those words wherever they appear.
