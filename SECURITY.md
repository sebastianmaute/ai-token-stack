# Security Policy

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub's
[private vulnerability reporting](https://github.com/sebastianmaute/ai-token-stack/security/advisories/new)
rather than in a public issue. Include the affected file, the steps to
reproduce, and the impact you expect.

You should get a first answer within 7 days. Fixes are released on `main`;
there are no maintained older versions.

## Scope

- `install-token-stack-claude.ps1` / `verify-token-stack-claude.ps1`: they
  edit `~/.claude/settings.json` and `~/.claude.json`, download a SigMap binary
  and install npm packages. Read them before running them.
- `pipeline-ai-optimizer/`: runs in CI with an `ANTHROPIC_API_KEY`. Treat the
  review it posts as untrusted model output.

The third-party tools the installer fetches (Caveman, SigMap, Context-Mode,
ast-grep) are maintained upstream; report issues in them to their projects.
