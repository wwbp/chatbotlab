# Security policy

## Report a vulnerability

Please report security problems privately. Do not open a public issue.

1. Go to the [Security tab](https://github.com/wwbp/chatbotlab/security) of this repository.
2. Click **Report a vulnerability**.
3. Tell us what you found, how to reproduce it, and what an attacker could do with it.

We will reply in the advisory thread. We fix confirmed problems on `main` and
credit you in the advisory, unless you ask us not to.

## Supported version

Only the latest `main` gets security fixes. `main` is what runs on the live
site. Older commits and forks are not supported.

## Scope

In scope:

- The backend in `api/` (Django API and admin panel).
- The frontend in `web/` (participant chat UI).
- The deployment code in `infra/` and `.github/workflows/`.

Out of scope:

- Bugs in a third-party dependency that ChatbotLab cannot reach. Report those
  to the dependency. Dependabot tracks known ones.
- Problems in a self-hosted copy that come from its own configuration.
- Denial of service by volume, spam, and social engineering.

Do not access, change, or keep data that is not yours, including study
participants' messages. Test against a local copy (see the
[Quick start](README.md#quick-start)) where you can.
