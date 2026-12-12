### Added

- The enteric and foodborne data product, `contracts/products/enteric_foodborne.odps.yaml` ("Salmonella,
  STEC, Shigella trends and outbreaks?"), with its first output port `enteric_nndss_weekly`: a data product
  view of the NNDSS weekly mart that keeps the rows of 20 labels for FoodNet's pathogens and the other
  enteric and foodborne conditions NNDSS reports (without hepatitis A), each checked against the catalog.
  Every column passes through unchanged, so each count keeps CDC's flag, its meaning and its status;
  nothing is summed, and the contract says that post-diarrheal HUS and STEC may count the same patients.
  NORS outbreaks and BEAM isolates are later ports, never added to case counts. No tool reads views yet
  (ADR 0020, proposed).
