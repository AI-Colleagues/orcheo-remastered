# M6 evidence

M6 was **accepted on 2026-12-26**. The owner confirmed that the Ubuntu host used for verification is production and waived the independent-volume requirement. The ORCH-106 and ORCH-107 reviews are complete. See [host verification](verification-2026-12-26.md) for the other waivers and test limits.

- [Operator experience](operator-experience.md) (ORCH-107): how the host was
  installed and what got in the way.
- [Interface test](interface-test.md) (ORCH-106): the console and MCP.

## Checked so far, 2026-12-25

On the production host, reached on loopback: `719db05`, then upgraded with the
session-settings fix.

| Check | Result |
| --- | --- |
| `orcheo doctor` | Passes, with `STATE_VOLUME_NOT_INDEPENDENT` |
| Restart of both services, twice | Active again, history verified, not paused |
| All 55 API, sign-in, MCP and event routes without a token, then with a wrong one | Refused, except `GET /auth/options`, `POST /auth/email/start` and `POST /auth/email/verify`, which are public sign-in routes |
| Payload key, credential key, operator token and database password in the service journal | None found |
| Upgrade by the guide's procedure | Completed; no published revision existed to check, so this is not the M4 upgrade check |
| Session settings through the database pooler | 15 s statement and lock timeouts, synchronous commits on |
| Privileges of the hosted database's public API roles on Orcheo's tables | None |

Through the public address, written here as `https://app.example.com`:

| Check | Result |
| --- | --- |
| All 56 API, sign-in, MCP, event and webhook routes without a token | Only `GET /auth/options` and the two email sign-in routes answer; `/mcp` challenges with its resource metadata; an unknown webhook is 404 |
| OAuth metadata | Issuer and endpoints are on `https://app.example.com` |
| Lockout after wrong tokens | Applies to the sending address only, and a forged `X-Forwarded-For` does not escape it |

Remote connections `tracker` (`linear`, OAuth) and `source` (`github_remote`,
GitHub's read-only repository tools, static token) are declared from the host
with `orcheo connections apply`.

`tracker` was then signed in from the console. So was `github`, a third
connection that signs in to GitHub with OAuth through a GitHub App. `source`
was never given a token. It was disabled, then removed on 25 December 2026
with the new Remove action, so **no static-token server is connected**, which
the plan required at that time. The owner later skipped the static-token check.

A recipe published over MCP ran once against the real services: it read a test
repository's release through `github` and created one Linear issue through
`tracker` (see the [interface test](interface-test.md)). No trigger was
involved.

## Follow-up verification

See the [2026-12-26 host verification](verification-2026-12-26.md) for the
isolated takeover drill, signed public webhook, OAuth MCP exercises and
schedule observation window.

## Release decision

- The real GitHub release webhook, live agent notification and isolated
  candidate-upgrade drill passed on 2026-12-26.
- The owner accepted the observed schedule firings and worker restart and
  waived the full 24-hour window. The test trigger was paused.
- Restore verification and the static-token check were skipped.
- The owner accepted M6 and waived the independent-volume requirement for
  the production host. The single-disk warning remains.
- The database permission protection passed isolated hosted testing and was
  deployed to production on 2026-12-26. Both services are active.
