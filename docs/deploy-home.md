# Deploy on a home server

The service runs in one container. It publishes no port. A caller reaches it at `http://research-api:8000` on a shared Docker network.

You need Docker with Compose v2, git and outbound HTTPS to your provider. Run each command in the folder of the repository.

## First start

1. Get the code.

   ```bash
   git clone <repository URL> agent-research
   cd agent-research
   ```

2. Make a folder for the settings, outside the repository.

   ```bash
   D="$HOME/agent-research-config"
   mkdir -p -m 700 "$D"
   ```

   Keep `D` set in this shell for the next steps.

3. Make the configuration file and the env file with mode 0600.

   **WARNING:** This step replaces the files of an earlier installation. Do it only for a first start.

   ```bash
   install -m 600 config.example.toml "$D/config.toml"
   install -m 600 env.example "$D/research.env"
   ```

   Check: `ls -l "$D"` shows `-rw-------` for each file.

4. Write the provider key into `research.env`, after `RESEARCH_API_KEY=`.

   **WARNING:** Never put this file into a repository, a chat or a log.

5. Set `base_url` and the prices in `config.toml`.

6. Build the image.

   ```bash
   docker build -t agent-research:local .
   ```

   Check: the command ends with exit status 0.

7. Make a token for one caller.

   ```bash
   docker run --rm agent-research:local token
   ```

   Check: the output has one line `token:` and one line `token_sha256`.

8. Add a caller table to `config.toml`. Use the example at the end of the file. Paste the `token_sha256` line.
9. Put the token into the secret store of the caller. The command does not show it again.
10. On a Linux host, let the container user read the configuration.

    ```bash
    sudo chown 10001 "$D/config.toml"
    ```

    Check: `ls -ln "$D"` shows the owner `10001` for `config.toml`. From now on, edit it with `sudo nano "$D/config.toml"` and check the owner again.

11. Make the shared network. Each caller container must join it.

    ```bash
    docker network create research-net
    ```

12. Write the Compose settings. This file holds paths and no secret.

    ```bash
    printf 'RESEARCH_NETWORK=research-net\nRESEARCH_ENV_FILE=%s\nRESEARCH_CONFIG_FILE=%s\n' \
        "$D/research.env" "$D/config.toml" > "$D/compose.env"
    ```

13. Start the service.

    ```bash
    docker compose --env-file "$D/compose.env" up -d --build
    ```

14. Check the health. Wait some seconds first.

    ```bash
    docker compose --env-file "$D/compose.env" exec research \
        python -c "import urllib.request; print(urllib.request.urlopen('http://research-api:8000/healthz').read())"
    ```

    Check: the output is `b'{"status":"ok"}'`. If not, read `docker compose --env-file "$D/compose.env" logs research`. A line `refused (bad_config)` names the field to correct.

## Reach it from the host

Set the folder variable first.

```bash
D="$HOME/agent-research-config"
```

The default publishes no port. To use the API from the host only, add the override file. It publishes on `127.0.0.1`.

```bash
docker compose -f compose.yaml -f compose.port.yaml --env-file "$D/compose.env" up -d
curl http://127.0.0.1:8000/healthz
```

Check: the reply is `{"status":"ok"}`. Use both `-f` options in each later `up` command. Set `RESEARCH_PORT` in `compose.env` for another port.

## Change the settings

Set the folder variable first.

```bash
D="$HOME/agent-research-config"
```

1. Edit `research.env` with an editor. On a Linux host, edit the configuration with `sudo nano "$D/config.toml"`.

   On a host that is not Linux, use a normal editor.

   Check: on a Linux host, `ls -ln "$D"` still shows the owner `10001` for `config.toml`.

2. Make the container again, so that it reads the files.

   ```bash
   docker compose --env-file "$D/compose.env" up -d --force-recreate
   ```

3. Check the health as in step 14.

## Update

Set the folder variable first.

```bash
D="$HOME/agent-research-config"
```

**WARNING:** An update stops the container. A job that needs more than 20 minutes to finish becomes `interrupted`.

1. Get the new code with `git pull`.
2. Build and start it.

   ```bash
   docker compose --env-file "$D/compose.env" up -d --build
   ```

3. Check the health as in step 14.

## Stop

Set the folder variable first.

```bash
D="$HOME/agent-research-config"
```

```bash
docker compose --env-file "$D/compose.env" stop
```

Check: `docker compose --env-file "$D/compose.env" ps -a` shows `Exited (0)`.

**WARNING:** Do not add `--volumes` to `docker compose down`. It deletes the jobs and the record of the spend.

## What a restart does

- The service takes no new job and starts no queued job after the stop signal.
- Running jobs finish. Docker waits 20 minutes (`stop_grace_period`) and then kills the process.
- A queued job runs after the next start.
- A job that was running when the process ended becomes `interrupted`. It never runs again. Its caller is charged the saved cost plus the headroom of the model.
- The rate limit counts start again at zero.

The default job timeout is 900 seconds. A job can ask for more, up to `maximums.timeout_seconds`, which is 3600 in the example. If long jobs must survive a stop, raise `stop_grace_period` in `compose.yaml`, or lower that maximum.

## Back up the data

Set the folder variable first.

```bash
D="$HOME/agent-research-config"
```

The volume holds the jobs and the record of the spend. Without it, the monthly spend starts again at zero.

1. Stop the service.
2. Copy the volume into a file with mode 0600.

   ```bash
   (umask 077; docker run --rm -v agent-research_research-data:/data:ro python:3.13-slim tar czf - -C /data . > "$D/research-data.tgz")
   ```

3. Check the archive: `tar tzf "$D/research-data.tgz"` lists `./jobs.db`.
4. Start the service with `docker compose --env-file "$D/compose.env" start`.

**WARNING:** The archive holds job content. Protect it like the env file.
