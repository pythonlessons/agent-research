# Deploy on a public server

Do all steps of [deploy-home.md](deploy-home.md) first. This page lists what public exposure adds. For the MCP endpoint, also see [mcp.md](mcp.md#on-a-public-host).

**WARNING:** The service speaks plain HTTP. Never publish it without TLS. Without TLS, each person on the path can read the tokens and the jobs.

## Before you publish

1. Set a spend limit at your provider. The caps of the service use your configured prices and are not exact.

   Check: the provider console shows the limit.

2. Set small caps for each caller: `max_usd_per_job`, `monthly_usd_cap` and `requests_per_minute`. Give each caller only the profiles and models that it needs.

3. Make each token with the `token` command. It uses 32 random bytes. Never choose a token yourself.

4. Close each port in the firewall of the server, except the TLS port of the proxy and your administration port.

   Check: a port scan from another host shows only these ports.

## Put a TLS reverse proxy in front

1. Choose how the proxy reaches the service:
   - A proxy container joins the shared network and calls `http://research-api:8000`. The service publishes no port.
   - A proxy on the host calls `http://127.0.0.1:8000`. Start the service with `compose.port.yaml`.

   **WARNING:** Do not change the address in `compose.port.yaml` to `0.0.0.0`. That publishes plain HTTP.

2. Give the proxy a valid certificate for your host name.
3. Set a request body limit of 1 MiB in the proxy.
4. Set a rate limit by client IP in the proxy for failed authentication. The service limits only requests with a valid token. It does not slow down wrong tokens. If the proxy cannot count HTTP 401 replies, limit all requests by client IP.

   Check: many requests with a wrong token from one host are refused by the proxy.

5. Set a time limit in the proxy for reading the request headers, and one for reading the request body. The service sets no such limit, so a slow client can hold a connection.

   Check: the proxy closes a connection that sends only a part of its headers.

6. Set a limit on the open connections in the proxy, in total and for each client IP.

   Check: the proxy refuses a connection above the limit.

7. Keep request headers out of the proxy log. The `Authorization` header holds the token.
8. Check from another host:

   ```bash
   curl https://<your host name>/healthz
   curl -i https://<your host name>/v1/jobs/none
   curl -m 5 http://<your host name>:8000/healthz
   ```

   Check: the first reply is `{"status":"ok"}`. The second reply is HTTP 401. The third command fails.

9. Read the proxy log. Check that it holds no `Bearer` text.

## Replace a token

A caller has one token. The old token stops when the new one starts, with no time in which both work.

Set the folder variable first.

```bash
D="$HOME/agent-research-config"
```

1. Make a new token with `docker run --rm agent-research:local token`.
2. Put the new token into the secret store of the caller. Do not use it yet. The old token still works.
3. Replace `token_sha256` of the caller with `sudo nano "$D/config.toml"`. The old token still works, because the container did not read the file again.

   Check: `ls -ln "$D"` still shows the owner `10001` for `config.toml`.

4. Make the container again.

   ```bash
   docker compose --env-file "$D/compose.env" up -d --force-recreate
   ```

   Now only the new token works.

5. Let the caller use the new token.

   Check: a request with the old token gets HTTP 401. A request with the new token does not.

Keep the caller name. The jobs and the spend belong to the name.

## A leaked token

**WARNING:** Each person with the token can spend money up to the monthly cap. Act at once.

Set the folder variable first.

```bash
D="$HOME/agent-research-config"
```

1. Remove each table of the caller with `sudo nano "$D/config.toml"`. These are `[callers.<name>]` and, if it exists, `[callers.<name>.mcp_defaults]`. Do not make the container yet. The old token works until step 3.

   **WARNING:** If the defaults table stays, the service refuses the configuration and does not start.

   Check: `ls -ln "$D"` still shows the owner `10001` for `config.toml`.

2. If the running jobs must stop at once, kill the service. Skip this step to let them finish.

   **WARNING:** This step also ends the running jobs of each other caller. Each one becomes `interrupted` and is charged.

   ```bash
   docker compose --env-file "$D/compose.env" kill
   ```

3. Make the container again.

   ```bash
   docker compose --env-file "$D/compose.env" up -d --force-recreate
   ```

   Check: a request with the old token gets HTTP 401. The queued jobs of the caller fail with `not_allowed`.

4. Check the spend at your provider.
5. Add the caller table again with a new token. Use the same name, so that the jobs and the spend stay with it.
6. Change the provider key if the env file or the server was exposed.

## Back up

Back up the data volume as in [deploy-home.md](deploy-home.md) if the record of the spend matters. Keep the backup off the server, and protect it.
