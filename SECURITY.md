# Security

## Reporting

Do not open public issues containing API keys, passwords, personal chat records, or deployment credentials. Revoke exposed keys immediately and report the issue privately to the repository owner.

## Public-beta security model

The public beta uses a random browser guest ID plus an HMAC-signed guest token for lightweight data isolation. Existing guest IDs that already own a cat can be migrated without deleting local data. Set a long random `GUEST_TOKEN_SECRET` and `GUEST_REQUIRE_SIGNED=true` in production.

Chat, adoption and adventure-claim endpoints include per-guest and per-IP daily limits. Provider failures use bounded retries and local fallbacks, and provider credentials or message contents are not written to application logs.

This is still a guest-session model, not authenticated accounts. Do not store sensitive production data. A full production release should add authenticated accounts, HTTPS, Redis-backed distributed rate limits, account/data deletion, privacy disclosures, encrypted off-site backups and monitoring.
