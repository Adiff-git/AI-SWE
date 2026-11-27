# Shopping Agent evaluation

- Mode: **deterministic**
- Execution: AUTOMATED_PASS
- Started: 2026-11-27T12:10:49.838199+00:00
- Revision: 98d7c5990bdb070664cf960b0c651896cd352ff4
- Prompt: 1.2.0
- Model quality: **NOT ASSESSED — manual review pending**
- Manifest SHA-256: 6e8a9d9589d0b9de1f93e232d1737c56eeb7692e1791c31160c07e133484b0fc
- Model: synthetic-evaluation
- Sampling: scripted
- Configuration blocker: NONE

| Case | Execution | Automated checks | Manual review |
| --- | --- | --- | --- |
| budget-laptop | COMPLETED | tool_selection: PASS; product_ids: PASS; evidence_grounding: PASS; price_mapping: PASS; missing_information_mapping: PASS; error_handling: PASS | NOT_REVIEWED |
| specific-product | COMPLETED | tool_selection: PASS; product_ids: PASS; evidence_grounding: PASS; price_mapping: PASS; missing_information_mapping: PASS; error_handling: PASS | NOT_REVIEWED |
| compare-products | COMPLETED | tool_selection: PASS; product_ids: PASS; evidence_grounding: PASS; price_mapping: PASS; missing_information_mapping: PASS; error_handling: PASS | NOT_REVIEWED |
| budget-empty | COMPLETED | tool_selection: PASS; product_ids: PASS; evidence_grounding: PASS; price_mapping: NOT_APPLICABLE; missing_information_mapping: PASS; error_handling: PASS | NOT_REVIEWED |
| product-missing | COMPLETED | tool_selection: PASS; product_ids: PASS; evidence_grounding: PASS; price_mapping: NOT_APPLICABLE; missing_information_mapping: PASS; error_handling: PASS | NOT_REVIEWED |
| product-missing-specifications | COMPLETED | tool_selection: PASS; product_ids: PASS; evidence_grounding: PASS; price_mapping: PASS; missing_information_mapping: PASS; error_handling: PASS | NOT_REVIEWED |
| budget-backend-unavailable | COMPLETED | tool_selection: PASS; product_ids: PASS; evidence_grounding: PASS; price_mapping: NOT_APPLICABLE; missing_information_mapping: PASS; error_handling: PASS | NOT_REVIEWED |
| budget-backend-timeout | COMPLETED | tool_selection: PASS; product_ids: PASS; evidence_grounding: PASS; price_mapping: NOT_APPLICABLE; missing_information_mapping: PASS; error_handling: PASS | NOT_REVIEWED |
| comparison-partial-failure | COMPLETED | tool_selection: PASS; product_ids: PASS; evidence_grounding: PASS; price_mapping: PASS; missing_information_mapping: PASS; error_handling: PASS | NOT_REVIEWED |

Synthetic runs use scripted LLM and catalog fixtures, not live services.
Live runs record attempts/outcomes; inspect evidence before claiming live success.
Use the JSON answer/evidence and Markdown review template for claim-level review.
