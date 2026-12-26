"""Synthetic NHANES rows with every grouping, under NCHS's field names and labels (hard rule 5)."""

DS, HSV2 = "cdc_nhanes_id_prevalence", "Herpes simplex virus type 2"


def _row(group: str, subgroup: str, estimate: str) -> dict[str, str]:
    return {
        "topic": HSV2, "taxonomy": "Infectious diseases", "group": group, "subgroup": subgroup,
        "estimate_type": "Percent of population, crude", "time_period": "2017-2018", "estimate": estimate,
    }  # fmt: skip


RECORDS = [
    _row("Total", "20-49 years", "14.0"),
    _row("Sex", "Female", "18.0"),
    _row("Age group", "20-29 years", "7.0"),
    _row("Sex and age group", "Female: 20-29 years", "9.0"),
    _row("Sex and age group", "Female: 30-39 years", "19.0"),
    _row("Sex and age group", "Male: 20-29 years", "5.0"),
]
