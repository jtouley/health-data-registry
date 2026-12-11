### Added

- The enteric and foodborne product's first port: `enteric_nndss_weekly` ("Salmonella, STEC, Shigella trends and
  outbreaks?"). A dbt view over the NNDSS weekly fact that keeps 20 enteric and foodborne labels (FoodNet's pathogens
  and the other enteric conditions NNDSS reports, without hepatitis A), matched exactly as CDC writes them, and names
  each label's disease. Every count keeps CDC's flag and its meaning; nothing is summed, and the contract says that
  post-diarrheal HUS and STEC may count the same patients. NORS outbreaks and BEAM isolates are later ports of the
  same product, never added to case counts. No tool reads it yet.
