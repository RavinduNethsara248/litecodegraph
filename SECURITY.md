# Security Policy

## Supported versions

| Version | Supported |
|---|---|
| 0.6.x (latest) | ✅ |
| < 0.5 | ❌ — please upgrade |

Security fixes land in the latest release line; there are no
backported patches for older versions.

## Reporting a vulnerability

Please do **not** open a public issue for a security vulnerability.

Use GitHub's private vulnerability reporting for this repository
(the **Security** tab → **Report a vulnerability**) if it is
available. Include:

- the litecodegraph version and your Python version,
- a description of the issue and its impact,
- the smallest reproduction you can share (a minimal project that
  triggers it, the exact command, and what happens).

You can expect an acknowledgement, an assessment of severity, and —
once a fix is released — credit in the changelog if you'd like it.

## Threat model, briefly

litecodegraph is a local tool: it parses source files you point it at,
writes a SQLite database under `~/.codegraph/` (or a `--db` path you
choose), and serves queries locally via CLI or a stdio MCP process. It
makes no network calls and runs no daemon.

That said, it does parse untrusted input — other people's source code
and, via `--db`/`diff`, SQLite files — so parser crashes, path
traversal through crafted project layouts or import maps, and
malicious-database handling are all in scope for reports.
