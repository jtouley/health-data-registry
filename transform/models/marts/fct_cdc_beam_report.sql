-- Fact: BEAM Dashboard report data, enteric isolates (contracts/models/fct_cdc_beam_report.odcs.yaml).
-- Every row of the intermediate model, none removed and no value changed: clinical column names, and the
-- contract's note on a place code that is not the place of the same name (place_note, from partialPlaces).
-- The column CDC labels as a percent of isolates with clinically important antimicrobial resistance keeps its
-- published value under a name that doesn't call it a percent: whether it is one is an open question.
select
    pathogen,
    serotype_species,
    source_type,
    source_site,
    year,
    month,
    state as place,
    state_partial_note as place_note,
    number_of_isolates as isolates,
    outbreak_associated_isolates,
    new_outbreaks as new_multistate_outbreaks_in_state,
    new_outbreaks_us as new_multistate_outbreaks_us,
    percentage_of_outbreak_associated_isolates_with_clinically_important_antimicrobial_resistance
        as clinically_important_resistance_as_published,
    number_of_sequenced_isolates_analyzed_by_narms as isolates_analysed_by_narms,
    _snapshot_id,
    _raw_sha256
from {{ ref('int_cdc_beam_report') }}
