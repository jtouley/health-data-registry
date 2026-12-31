-- Coverage of each place in each year, per source (contracts/models/fct_dataset_place_year_coverage.odcs.yaml).
-- The rule coverage.Coverage.holds applies in the server:
--   * a declared place, and every place inside it at a level the source reports (its catalog geography), but a
--     city only when the city itself is declared;
--   * for each year of the source, the most specific declaration whose interval holds the year decides;
--   * none holds the year: not_covered;
--   * only part of the place: partial_catchment for a catchment (or other non-full kind), partial_counties for full
--     surveillance of some of its counties.
-- Years run from the source's first year to its last, or, while it is published, to the newest year in
-- int_observed_places, which holds only the sources whose coverage is reconciled (stored, with declared places and a
-- year column): read from the build's own inputs, never a date written here or today's.
with recursive ancestry as (
    select place_key, place_key as ancestor_key, place_level, 0 as depth
    from {{ ref('dim_place') }}
    union all
    select a.place_key, p.parent_key as ancestor_key, a.place_level, a.depth + 1 as depth
    from ancestry as a
    inner join {{ ref('dim_place') }} as p on a.ancestor_key = p.place_key
    where p.parent_key is not null
),

declared as (
    select * from {{ ref('dim_dataset_coverage') }}
),

-- Every (source, place) a declaration reaches, with how far below the declared place it sits.
reached as (
    select
        d.dataset_id,
        a.place_key,
        d.dim_dataset_coverage_sk,
        a.depth
    from declared as d
    inner join ancestry as a on d.place_key = a.ancestor_key
    where
        a.depth = 0
        or (a.place_level <> 'city' and list_contains(string_split(d.reported_levels, ' '), a.place_level))
),

newest as (
    select max(year) as year from {{ ref('int_observed_places') }}
),

years as (
    select distinct
        d.dataset_id,
        unnest(generate_series(
            d.dataset_first_year, coalesce(d.dataset_last_year, greatest(d.dataset_first_year, n.year))
        )) as year
    from declared as d
    cross join newest as n
),

candidates as (
    select
        r.dataset_id,
        r.place_key,
        y.year,
        r.depth,
        d.*
            exclude (dataset_id, place_key),
        d.place_key as declared_place_key
    from reached as r
    inner join declared as d on r.dim_dataset_coverage_sk = d.dim_dataset_coverage_sk
    inner join years as y on r.dataset_id = y.dataset_id
),

decided as (
    select
        dataset_id,
        place_key,
        year,
        arg_min(dim_dataset_coverage_sk, depth) filter (
            where year >= valid_from and (valid_to is null or year <= valid_to)
        ) as dim_dataset_coverage_sk,
        -- The denominator of the version that decides the year; with none in force (not_covered), the latest
        -- version of the most specific declaration's, as the row's context only (deterministic on a tie).
        coalesce(
            arg_min(denominator, depth) filter (
                where year >= valid_from and (valid_to is null or year <= valid_to)
            ),
            arg_min(denominator, depth * 100000 - valid_from)
        ) as denominator
    from candidates
    group by dataset_id, place_key, year
)

select
    x.dataset_id,
    x.place_key,
    x.year,
    case
        when c.dim_dataset_coverage_sk is null then 'not_covered'
        when c.coverage_kind = 'full' and c.part = 'whole' then 'covered'
        when c.coverage_kind <> 'full' and (c.depth = 0 or c.part = 'whole') then 'partial_catchment'
        when c.depth = 0 then 'partial_counties'
        when c.counties is null then 'unknown'
        when list_contains(string_split(c.counties, ' '), x.place_key) then 'covered'
        else 'not_covered'
    end as coverage_status,
    x.denominator,
    x.dim_dataset_coverage_sk
from decided as x
left join candidates as c
    on
        x.dim_dataset_coverage_sk = c.dim_dataset_coverage_sk
        and x.place_key = c.place_key
        and x.year = c.year
