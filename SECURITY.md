# Security Policy

## 1. Supported versions

aws-tui is pre-release. Until v0.9.0 is tagged, the default branch and the latest tagged release receive security fixes. After that, only the latest tagged release does.

| Version | Supported |
| ------- | --------- |
| default branch (`main`) | yes, until v0.9.0 is tagged |
| 0.9.x   | not yet: current package metadata, not yet tagged |
| 0.8.x   | no: never tagged; its changes are part of 0.9.0 |
| 0.7.x   | yes: latest tagged release |
| < 0.7   | no |

## 2. Reporting a vulnerability

Please report security issues privately to **kaveh.razavi@gmail.com** rather than opening a public issue. Include:

1. A description of the issue and its impact.
2. Steps to reproduce.
3. Any proof-of-concept code or sample artifacts.

We aim to acknowledge reports within 72 hours and to issue a patch within 14 days for confirmed vulnerabilities.

## 3. Scope

aws-tui parses `~/.aws/config`, `~/.aws/credentials` and the SSO cache with its
own code, and it calls AWS through `aioboto3`/`botocore`. It does not launch the
AWS CLI or initiate sign-in. Users run `aws sso login --profile <name>`
themselves when authentication is required. Reports about aws-tui's own readers
of those files, including the key reader for `~/.aws/credentials`, are in scope
for this project. Reports involving the AWS CLI, `botocore`, or upstream Python
libraries should be filed with those projects.

### 3.1. S3-compatible credentials use OS-backed secret storage

The in-TUI Settings form stores secrets in the OS keychain through the Python
`keyring` library. It persists only a `keychain:` reference in
`<config-dir>/config.toml` (see [Supported Platforms](docs/platforms.md#1-quick-reference) for the exact OS path). Credential updates write to the inactive one of two bounded revision services before the configuration reference changes. Thus, the previous committed credentials remain available if persistence fails.

Hand-authored
`credentials = "static"` entries
remain supported for compatibility, but their key fields are plaintext in
`config.toml` and trigger a launch-time warning toast.

### 3.2. Crash dumps can contain redacted log content

The crash-recovery flow writes a dump to `<cache-dir>/crash/<ts>.txt` containing the traceback, the last 1000 lines of the JSON log, and the last 100 user-action records. aws-tui redacts secret-like structured fields, key/value text, URL userinfo, and URL query strings before writing durable logs or crash reports.

If you added third-party logging or share a crash file with a maintainer, review the file first. No text redactor can prove arbitrary third-party output is safe.
