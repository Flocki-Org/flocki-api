# Trello operations

This is the API half of Trello setup. The web UI is a separate change. Live Trello was not connected. CI uses a mocked Trello OAuth and member API.

Each church authorises a church-controlled Trello account through a confidential OAuth 2.0 client with PKCE. Demo workspaces cannot start, complete, refresh, pause, revoke, or disconnect Trello.

Phase 1 covers connection states, callback state, encrypted tokens, refresh, reauthorisation, revocation, and disconnect. Board mapping, webhooks, and task sync are later phases.

## Server configuration

Set these on the API process before anyone connects Trello:

- `FLOCKI_TRELLO_KEY`: Fernet key, at least 32 characters. Generate one with:

```sh
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

- `FLOCKI_TRELLO_CLIENT_ID` and `FLOCKI_TRELLO_CLIENT_SECRET`: confidential OAuth 2.0 client credentials.
- `FLOCKI_TRELLO_REDIRECT`: optional exact callback URL registered on the OAuth client.

`FLOCKI_TRELLO_KEY_PREVIOUS` is optional. Decrypt tries the current key, then the previous key.

If the key or client credentials are missing, Trello calls return `503` `"Trello is not configured on this server"`.

Do not put keys, client secrets, access tokens, refresh tokens, or PKCE verifiers in logs, tickets, or frontend configuration. Status responses never return tokens.

On Render, the callback URL is `https://{tenantSlug}.flocki.cloud/api/integrations/trello/callback` unless `FLOCKI_TRELLO_REDIRECT` is set. Register every callback URL on the OAuth client. Locally the callback is `FLOCKI_DEV_API_ORIGIN` plus `/integrations/trello/callback`, or `http://127.0.0.1:8000/integrations/trello/callback`.

`render.yaml` does not currently declare the Trello variables. Add them as private Render environment variables before enabling Trello in production.

Requested scopes: `read:board:trello`, `write:board:trello`, `offline_access`. `read:organization:trello` is not requested until workspace listing needs it. Member-read and membership-write scopes are not requested.

## Church setup

Management routes need a signed-in account. Authorise, refresh, reauthorise, pause, resume, revoke, and disconnect require `integrations.manage`. `GET /integrations/trello` is available to a signed-in account and includes management fields only when that permission is present.

1. `POST /integrations/trello/authorize` returns an Atlassian consent URL. The API stores a short-lived single-use state bound to the tenant and initiating administrator, plus an encrypted PKCE verifier.
2. After consent, Trello redirects to `GET /integrations/trello/callback`. The callback consumes the state, exchanges the code with PKCE, checks scopes, and stores encrypted tokens.
3. Access tokens last about one hour. `POST /integrations/trello/connections/{id}/refresh` rotates the refresh token and stores the new pair. Refresh is serialised per connection.
4. `POST /integrations/trello/connections/{id}/reauthorise` starts a new consent flow for an existing connection.
5. `POST /integrations/trello/connections/{id}/revoke` clears stored tokens and marks the connection `reauthorisation_required`. Atlassian does not publish an app-side OAuth 2.0 revoke endpoint; the Trello user can also remove the grant from the Atlassian account.
6. `DELETE /integrations/trello/connections/{id}` disconnects locally and clears stored tokens.

Connection states: `pending`, `connected`, `degraded`, `reauthorisation_required`, `paused`, `disconnected`.

A Trello member already connected in the same church is rejected. Tokens stay encrypted at rest with a stored key version.

## Schema

Revision `070_trello_auth` creates tenant-owned `trello_oauth_states` and `trello_connections` with row-level security.
