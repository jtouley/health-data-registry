-- The owner decisions in force (contracts/models/owner_decisions_current.odcs.yaml): the latest event per subject,
-- by its place in the log (seq is unique: decisions.py numbers events 1, 2, 3, ... and the export is refused
-- otherwise). The subject is built exactly as decisions.Event.subject builds it.
with events as (
    select
        seq,
        kind,
        contract_id,
        contract_version,
        from_version,
        change_class,
        state,
        reason,
        actor,
        decided_at,
        idempotency_key,
        _export_sha256 as export_sha256,
        case
            when from_version is not null
                then kind || ':' || contract_id || ':' || from_version || '->' || contract_version
            else kind || ':' || contract_id || '@' || contract_version
        end as subject
    from {{ source('control_plane', 'owner_decisions') }}
)

select
    seq,
    kind,
    contract_id,
    contract_version,
    from_version,
    change_class,
    state,
    reason,
    actor,
    decided_at,
    subject,
    export_sha256,
    idempotency_key
from events
qualify row_number() over (partition by subject order by seq desc) = 1
