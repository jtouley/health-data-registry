-- No two versions of one source's declaration of one place hold the same year (SCD2 on the publisher's timeline;
-- the registry refuses overlaps first). is_current is the latest version by construction, so it isn't tested here.
with versions as (
    select
        dataset_id,
        place_key,
        valid_from,
        valid_to,
        lead(valid_from) over (partition by dataset_id, place_key order by valid_from) as next_from
    from {{ ref('dim_dataset_coverage') }}
),

overlapping as (
    select dataset_id, place_key, 'overlapping intervals' as problem
    from versions
    where next_from is not null and (valid_to is null or valid_to >= next_from)
)

select * from overlapping
