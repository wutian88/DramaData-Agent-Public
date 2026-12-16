# Server-side authorization

`Principal(user_id, role)` is an immutable server identity. `authenticate(token)` maps a credential digest to this identity or raises ValueError. The API must obtain it from the credential header, never question text, request role fields, or a UI role selector. A UI may select a preset credential for local demonstration and still calls the server normally.

`ROLE_POLICY` in `agent/auth.py` is the shared role-to-metric/table/column policy. `allowed_metric(principal, metric_id)` and `visible_tables(principal)` expose it. Unknown roles and metric names fail closed. Table mappings returned to callers are detached copies containing immutable column sets. The SQL guard uses exactly this policy.

| Role | Metrics | Tables and columns |
|---|---|---|
| content | DAU, new users, D1 retention | users and activity |
| ads | new users, ad spend, CPA, ROAS_D7 | users/spend; revenue facts limited to required amount/user/date/status columns, excluding transaction/event identifiers |
| finance | all 12 M1 metrics | six published DWD tables |
| admin | all 12 M1 metrics | six published DWD tables |

Ads needs revenue amounts to calculate ROAS. This is explicitly a column permission policy, not an aggregate-only disclosure guarantee: an ads identity can query its allowed revenue fields directly. Enforcing aggregate-only access would require separate published aggregate views and a policy change. No role gets staging tables, arbitrary paths, external catalogs or arbitrary tables.

## Credentials

Without DRAMA_AUTH_CONFIG, API startup fails closed by default. Only an explicit ALLOW_DEMO_AUTH=1 enables the public development tokens `demo-content`, `demo-ads`, `demo-finance`, `demo-admin`, mapping to the corresponding role and user ID equal to the token name. Lookup retains SHA-256 digests and uses constant-time digest comparisons. These published demo values are not production secrets.

Set `DRAMA_AUTH_CONFIG` to a server-controlled JSON file to replace all demonstration credentials:

```json
{"credentials":[{"sha256":"<64 lowercase hex characters>","user_id":"alice","role":"ads"}]}
```

Generate the digest of a high-entropy random API token; do not store plaintext tokens in this file or source control. Missing/invalid configuration, unknown roles, malformed hashes, empty identity names, and duplicate digests fail closed. Token lengths are bounded. The API loads and validates identities once in create_app and reuses that identity snapshot. Credential changes or revocations require a service restart. The standalone authenticate(token) helper reloads configuration only when no preloaded identities argument is supplied; this does not provide live revocation for an already running API. SHA-256 is appropriate for high-entropy API tokens, not human passwords. TLS, secure file permissions and deployment secret management remain deployment responsibilities.

## Integration requirements

Use this same policy in `/metrics`, retrieval before document lookup, and SQL AST validation. Sessions bind the creating user ID; cross-user access returns 403. Trace access admits only its creator or admin. These ownership checks belong to API/session storage, not this policy module. Return generic unauthorized messages without exposing restricted metric metadata. Authentication tests cover digest replacement, malformed configuration, denial defaults and caller isolation; API integration tests cover catalog, retrieval, session and trace enforcement.

M1.1：未指定DRAMA_AUTH_CONFIG时默认失败闭合；本机演示须显式ALLOW_DEMO_AUTH=1。测试用fixture显式启用，不能将测试环境默认授权当作服务默认。Spark运行时用admin做结构/路径预算复验，角色列权限由host执行器使用真实principal先行校验。
