-- A compatibility decision in force names the earlier version, the earlier contract text and the change class; any
-- other kind names none of them (decisions.check_event; contracts/control_plane/owner_decisions.odcs.yaml). The
-- columns may be empty, so a fill-rate check alone would pass a compatibility decision with all three missing. It
-- reads the model, not the source: a second reader of a plugin source loads it twice at once (transform_gen).
select seq, kind
from {{ ref('owner_decisions_current') }}
where (kind = 'contract_compatibility')
    <> (from_version is not null and from_contract_sha256 is not null and change_class is not null)
    or (kind <> 'contract_compatibility'
        and (from_version is not null or from_contract_sha256 is not null or change_class is not null))
