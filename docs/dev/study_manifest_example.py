# A study recorded, replayed from a newer copy, checked, and saved as a new revision: synthetic figures only.
from health_data_registry import study_manifest as sm

columns = [
    {"name": "place", "type": "text"},
    {"name": "year", "type": "integer"},
    {"name": "cases", "type": "integer", "nullable": True},
]


def study(rows, snapshot_id, retrieved_at):
    """A manifest for one get_series call. In a client, the rows come from the answer's pages (fmt="json"), and the
    input's source, fetch, hash, version and licence fields from get_provenance for the same source."""
    return {
        "schema": sm.SCHEMA,
        "schema_version": sm.SCHEMA_VERSION,
        "protocol": {
            "title": "Clinical C. auris cases by state and year (synthetic example)",
            "version": "1",
            "population": "Reported clinical cases, all ages",
            "inclusion": ["States: Michigan, Ohio", "Years: 2022 to 2023"],
        },
        "steps": [
            {
                "tool": "get_series",
                "arguments": {
                    "condition": "Candida auris, clinical",
                    "locations": ["Michigan", "Ohio"],
                    "year_start": 2022,
                    "year_end": 2023,
                },
            }
        ],
        "inputs": [
            {
                "source_id": "cdc_nndss_weekly",
                "publisher": "Centers for Disease Control and Prevention",
                "retrieved_at": retrieved_at,
                "snapshot_id": snapshot_id,
                "release_ref": None,
                "release_commit": None,
                "raw_sha256": ["0" * 64],
                "contract_version": "1.0.0",
                "semantic_version": "1.0.0",
                "app_revision": "0" * 40,
                "dependency_ref": "uv.lock:" + "0" * 64,
                "replay": "exact_replay",
                "redistribution": True,
                "licence": "public-domain-us-federal",
            }
        ],
        # Two pages of the answer, in any order: the result is the same.
        "result": sm.assemble_result(
            columns=columns, row_keys=["place", "year"], pages=[rows[2:], rows[:2]], row_count=len(rows)
        ),
    }


recorded = study(
    [["Michigan", 2022, 12], ["Michigan", 2023, 30], ["Ohio", 2022, None], ["Ohio", 2023, 7]],
    "cdc_nndss_weekly-20261201",
    "2026-12-01T00:00:00+00:00",
)
replayed = study(
    [["Michigan", 2022, 12], ["Michigan", 2023, 31], ["Ohio", 2022, None], ["Ohio", 2023, 7]],
    "cdc_nndss_weekly-20261210",
    "2026-12-10T00:00:00+00:00",
)

report = sm.verify(recorded, replayed, names={"cdc_nndss_weekly": "CDC NNDSS Weekly Data"})
print(report["verdict"])  # different
for sentence in report["said"]:  # what the physician reads
    print(sentence)
revision = sm.new_revision(recorded, replayed)  # the recorded study is kept as it was
print(revision["revision_of"] == sm.digest(recorded))  # True
