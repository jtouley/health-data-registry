# Retrieval eval: vector RAG vs GraphRAG (24 questions, k=5)

| Vector store | Method | recall@k | hit@1 | MRR |
|---|---|---|---|---|
| neo4j | Vector RAG | 0.84 | 0.88 | 0.91 |
| neo4j | GraphRAG | 0.98 | 0.88 | 0.92 |
| lance | Vector RAG | 0.81 | 0.88 | 0.90 |
| lance | GraphRAG | 0.98 | 0.83 | 0.90 |

Recall@k per question, and the gold datasets each method missed:

| Question | neo4j vector | neo4j graph | lance vector | lance graph | Missed |
|---|---|---|---|---|---|
| Where can I find carbapenem-resistant Klebsiella in hospital infections by state? | 1.00 | 1.00 | 1.00 | 1.00 | - |
| Which sources track MRSA? | 0.50 | 1.00 | 0.50 | 1.00 | neo4j vector: cdc_nhsn_ar_hai; lance vector: cdc_nhsn_ar_hai |
| Lyme disease counts by county over the last 30 years | 1.00 | 1.00 | 1.00 | 1.00 | - |
| Has tuberculosis been going up? | 0.33 | 1.00 | 0.33 | 1.00 | neo4j vector: cdc_nndss_weekly, detroit_dhd_epi_annual; lance vector: cdc_nndss_weekly, detroit_dhd_epi_annual |
| Syphilis cases in Detroit | 0.50 | 1.00 | 0.50 | 1.00 | neo4j vector: cdc_nndss_weekly; lance vector: cdc_nndss_weekly |
| How many people were hospitalized with RSV, as a rate? | 1.00 | 1.00 | 1.00 | 1.00 | - |
| Share of emergency department visits for flu | 1.00 | 1.00 | 1.00 | 1.00 | - |
| Hepatitis C cases in each state | 1.00 | 1.00 | 0.50 | 1.00 | lance vector: cdc_nndss_weekly |
| Measles cases in Michigan counties this year | 1.00 | 1.00 | 1.00 | 1.00 | - |
| MMR vaccination coverage among kindergartners | 1.00 | 1.00 | 1.00 | 1.00 | - |
| Salmonella infections by state | 0.50 | 1.00 | 0.50 | 1.00 | neo4j vector: cdc_nndss_weekly; lance vector: cdc_nndss_weekly |
| C. diff infection rates | 1.00 | 1.00 | 1.00 | 1.00 | - |
| Invasive pneumococcal disease | 0.50 | 1.00 | 0.50 | 1.00 | neo4j vector: cdc_nndss_weekly; lance vector: cdc_nndss_weekly |
| New HIV infections around the world | 1.00 | 1.00 | 1.00 | 1.00 | - |
| How common is herpes in the US population? | 1.00 | 1.00 | 1.00 | 1.00 | - |
| I need a social vulnerability measure to explain county infection rates | 1.00 | 1.00 | 1.00 | 1.00 | - |
| Population denominators for county rates | 1.00 | 1.00 | 1.00 | 1.00 | - |
| Conference abstracts on infection prevention and hospital epidemiology | 0.75 | 0.50 | 0.50 | 0.50 | neo4j vector: shea_abstracts; neo4j graph: icid_abstracts, shea_abstracts; lance vector: apic_abstracts, shea_abstracts; lance graph: apic_abstracts, shea_abstracts |
| Whooping cough reports this season | 1.00 | 1.00 | 1.00 | 1.00 | - |
| Deaths from COVID, flu and RSV | 1.00 | 1.00 | 1.00 | 1.00 | - |
| Resistant Acinetobacter | 1.00 | 1.00 | 1.00 | 1.00 | - |
| Percent of lab tests positive for respiratory viruses | 1.00 | 1.00 | 1.00 | 1.00 | - |
| Zika virus disease | 0.00 | 1.00 | 0.00 | 1.00 | neo4j vector: cdc_nndss_weekly; lance vector: cdc_nndss_weekly |
| RSV vaccine uptake in older adults | 1.00 | 1.00 | 1.00 | 1.00 | - |
