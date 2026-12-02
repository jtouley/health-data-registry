# Vendored JSON schemas

The Bitol project's JSON schemas for the two standards this repository's contracts follow, copied byte for byte
so contracts are validated offline (`tests/test_contract_schemas.py`, and the odcs-data-contracts skill's
validator in `.claude/skills/odcs-data-contracts/scripts/validate_contract.py`, which never downloads a schema).
Apache-2.0, Copyright The Bitol Contributors; see [NOTICE](NOTICE).

| File | From | Commit | sha256 |
|---|---|---|---|
| `odcs-json-schema-v3.2.0.json` | [bitol-io/open-data-contract-standard](https://github.com/bitol-io/open-data-contract-standard), `schema/` | `7c7597ee04ec58f67ea4a9cbcddab2043ff7d01f` (17 Nov 2026) | sha256 `16ebaf8e8e295ed82044d11305396dbf8e09f04ce2fd3f57a8fe2d54becba601` |
| `odps-json-schema-v1.1.0.json` | [bitol-io/open-data-product-standard](https://github.com/bitol-io/open-data-product-standard), `schema/` | `5f54a17296c3f294ea40c949a2a5ef268c20eb6b` (11 Sep 2026) | sha256 `b7eae1af15b3c6b18e5dffaa2119212acb38ec73286933c76d16c8712e0d90d1` |

The `vX.Y.Z` files upstream are rolling: Bitol fixes them in place, so a contract can pass one copy and fail a
newer one. To update, copy the file from a newer commit, record that commit and the new sha256 here, and run
`uv run pytest tests/test_contract_schemas.py`.
