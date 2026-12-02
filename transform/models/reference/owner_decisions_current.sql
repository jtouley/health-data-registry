-- The owner decisions in force (contracts/models/owner_decisions_current.odcs.yaml): the latest event per subject,
-- by its place in the log. seq is unique: the source's unique test checks it, and the dbt_raw plugin refuses an
-- export whose events don't run 1, 2, 3, ... before dbt reads a row (decisions.validate_export, as the server).
-- The subject is built as decisions.Event.subject builds it; tests/test_contract_compatibility.py runs this SQL on
-- events of every kind and compares the two, and transform/models/unit_tests/owner_decisions_current.yml pins it.
with events as (
    select
        seq,
        kind,
        contract_id,
        contract_version,
        contract_sha256,
        from_version,
        from_contract_sha256,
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
    contract_sha256,
    from_version,
    from_contract_sha256,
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
