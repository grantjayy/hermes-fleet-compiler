# Reference

This page describes the behavior of `bin/fleet` in detail. The [README](../README.md) covers setup and the common commands.

## Files

The configuration repository holds these files. `bin/fleet` reads them from the folder above its own `bin/` folder.

- `fleet.yaml`: machines, profiles, plugin pins and the optional features.
- `shared/config.yaml`: settings for every machine that inherits it.
- `shared/<layer>.yaml`: one file per name in a machine's `layers`.
- `shared/machines/<machine>.yaml`: optional settings for one machine.
- `profiles/<machine>/<profile>.yaml`: required settings for one profile.
- `souls/souls.yaml` and `souls/fragments/<fragment>.md`: the SOUL sources.

The build writes these files on each machine:

- `config.yaml` and `SOUL.md` in each profile home. `default` is `~/.hermes`. Any other profile is `~/.hermes/profiles/<profile>`.
- `~/.hermes/fleet-manifest.json`: the hash of each output after the last write.
- `~/.hermes/plugins/<plugin>` and `~/.hermes/plugins/.install-metadata.json` for pinned plugins.
- `~/.hermes/cache/`: state for the secret refresh, the alerts and the push targets.

## Build rules

- The build compiles every profile of the machine before it writes anything. Any source error stops the build.
- A profile listed in `fleet.yaml` must have a source file. A profile without a home folder is skipped.
- The build refuses to run when `config.yaml` in the managed folder has content. Hermes would apply that file over every profile.
- Before a write, every existing output must match its hash in the manifest. A missing output, an output that the manifest does not list, or a changed output stops the build.
- A YAML output is hashed by its parsed content, so a new layout with the same values is not a change. A manifest entry that holds a raw byte hash is also accepted.
- Each output is written to a temporary file with the final mode, then moved into place. The manifest is updated after each file, so a later failure does not make earlier writes look like hand edits.
- A generated file keeps its mode. A new file gets mode 644. An output that is a symbolic link is replaced by a regular file, and the link target stays as it was.
- `build` changes only the files whose content differs.
- `safe-build` copies every output and the manifest first. If any step fails, it restores them.

## SOUL rules

- A SOUL entry is a list of fragment names or the name of another entry. A loop of names stops the build.
- A fragment name must be a plain file name in `souls/fragments/`.
- Each fragment loses its leading and trailing newlines. The fragments join with one blank line, and the result ends with one newline.
- Jinja2 renders the result with the machine's `vars`. An undefined variable stops the build.
- The build refuses to run while `souls/fragments/` holds a Syncthing conflict copy, a file with `.sync-conflict-` in its name.
- `own_soul` and `render_souls: false` remove `SOUL.md` from the outputs. The build then never reads or writes that file.

## Layer rules

- A name in `layers` must be a plain file name that does not start with a dot. The file `shared/<name>.yaml` must exist.
- `explain` reports a value from a layer with the layer's name.
- Avoid the names `shared`, `machine` and `profile` for a layer, because `explain` uses them for the fixed layers.

## Plugins

`plugins` in `fleet.yaml` pins plugin repositories:

```yaml
plugins:
  my-plugin:
    source: https://example.com/my-plugin.git
    revision: 0123456789abcdef0123456789abcdef01234567
```

- The build clones a pinned plugin into `~/.hermes/plugins/<plugin>` when a built profile on the machine lists it in `plugins.enabled`. It checks out the exact revision, detached.
- When the checkout is on another revision, the build fetches and checks out the pin. It refuses when the checkout has uncommitted changes.
- The clone happens before the build writes a `config.yaml` that enables the plugin.
- `manage_plugins: false` turns off plugin links and plugin checkouts on a machine. A list limits the checkouts to the plugins named in it.
- Each profile other than `default` gets `plugins` as a link to `../../plugins`. The build refuses a profile `plugins` folder that has content, or a link that points elsewhere.

## Optional features

Each feature below is off until its setting exists.

### Sync

`bin/fleet sync` is meant for a timer that runs every minute. It does these steps in order:

1. Wait while any changed file in the repository is younger than 30 seconds.
2. Compile every profile of every machine. A failure stops the sync before it commits.
3. Commit every change with the message `fleet: edit on <machine>`.
4. Fetch, rebase onto the upstream branch, and push. A failed attempt runs again after 5 seconds, then after 10 seconds, for 3 attempts in total. A rebase conflict is aborted, so the checkout stays usable. The sync refuses to start while someone else's rebase is in progress.
5. If the rebase changed `bin/fleet`, start the sync again with the new code.
6. Build this machine.
7. Run the secret refresh, when a profile enables it.
8. Push to the machines in `push`.
9. Clear the alert state.

### Push to other machines

```yaml
machines:
  desktop:
    push:
      server: {ssh: server.example.com, path: fleet-config}
  server:
    manage_plugins: [my-plugin]
```

After each successful sync, the machine copies the repository to `<ssh host>:<path>` with `rsync --delete`. It then runs `HERMES_FLEET_MACHINE=<machine> ~/.local/bin/uv run --quiet --script <path>/bin/fleet safe-build` on that host. The target needs uv at `~/.local/bin/uv`, which is where the uv installer puts it. `bin/fleet` must be inside the repository, because the target runs the copy.

The commit of the last successful push is kept in `~/.hermes/cache/fleet-push-<machine>.json`. The next sync pushes again only after a new commit.

A push target may have no access to the plugin sources. A machine that appears in any `push` map clones and fetches its pins only from mirrors at `~/.hermes/plugin-mirrors/<plugin>.git` on that machine. The pushing machine fills those mirrors, but only for the plugins that the target's `manage_plugins` lists. So a push target that uses pinned plugins must set `manage_plugins` to a list, as in the example above. With the default `true`, a pin install or update on the target fails when its mirror has not been seeded. The pushing machine sends each listed pin from its own `~/.hermes/plugins/<plugin>` checkout, so that checkout must exist on the pushing machine too.

### Secret refresh from OpenBao or Vault

Some scripts read a profile's `.env` file directly, while Hermes can read secrets from OpenBao or Vault. The secret refresh copies vault values into existing `.env` lines, so one change in the vault reaches both. It reads this block from the compiled configuration of each profile:

```yaml
secrets:
  vault:
    enabled: true
    addr: https://vault.example.com
    mount_point: secret
    paths: [hermes/shared, hermes/laptop]
```

- `addr` falls back to `VAULT_ADDR` in the profile's `.env`. `mount_point` defaults to `secret`. A single `path` works in place of `paths`.
- The refresh logs in with AppRole, using `VAULT_ROLE_ID` and `VAULT_SECRET_ID` from the profile's `.env`. It reads each path from the KV version 2 engine. A later path wins. It revokes its token at the end.
- It rewrites only lines that already exist and whose value differs. It never adds a line and never changes a `VAULT_` line. It prints the names of changed keys, never the values.
- Before the first change, it saves `.env.bak-before-openbao-sync` with mode 600. The rewritten file keeps its mode.
- `sync` runs the refresh at most once every 10 minutes. `bin/fleet env-sync` runs it at once.
- A failed profile prints only the error type. `env-sync` then exits with status 1, and `sync` continues.

### Failure alerts to Discord

```yaml
machines:
  desktop:
    alert_channel: "123456789012345678"
```

When `sync` fails on a machine with `alert_channel`, the tool posts the error to that Discord channel. It uses `DISCORD_BOT_TOKEN` from `~/.hermes/.env`. A missing token is an error.

- A failure alerts only after sync has failed without a break for 10 minutes. A failure that clears within that time never alerts.
- Each distinct error alerts once. A successful sync clears the state in `~/.hermes/cache/fleet-sync-alert.json`.
- The message holds at most 1800 characters of the error and mentions nobody.
- When the post fails, the original sync error still reaches the caller.

### Claude Code version pin

```yaml
claude_code:
  version: 2.1.284
```

On each machine where `claude_code` is not false, the build keeps the native Claude Code command line tool on this version:

- When `~/.local/share/claude/versions/<version>` is missing, it runs `claude install <version>` with an installed build.
- It points `~/.local/bin/claude` at that version. It refuses when `~/.local/bin/claude` is a regular file.
- It sets `DISABLE_AUTOUPDATER=1` under `env` in `~/.claude/settings.json` and keeps every other setting.

## Tests

```sh
uv run --with pyyaml --with jinja2 python -m unittest discover tests
```

`tests/test_fleet.py` copies `tests/fixtures/basic` into a temporary folder for each test and points the module at it. `tests/test_example.py` runs the real command line on `examples/` in a temporary home folder. No test touches the real `~/.hermes` or the network.
