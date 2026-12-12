# TeamSplatBot

TeamSplatBot polls public Dungeon Crawl Stone Soup game logs over HTTPS and
announces team deaths, wins, and milestones to Discord. It requires Python 3.11+
and uses the standard library.

## Configuration

Copy `config.example.toml` and set your roster, Discord bot token, channel IDs,
and source URLs. Set `aux_channel_id` to the channel for all announcements and
`main_channel_id` to a different channel in the same Discord server for wins
and selected milestones. Grant the bot View Channel and Send Messages in both channels. Existing
configs with `channel_id` still use that channel as aux. Keep the populated
TOML private.

The roster applies across all servers. Matching is case-insensitive, and
announcements retain the spelling from the log. Server codes are three or
four uppercase letters. A game with `ktyp=winning` uses the win template.
Quitting and leaving are skipped. Other nonempty `ktyp` values use the death
template.

To enable milestones for a server, set its `milestones_log_url` and add the
`started` and `milestone` templates from the example TOML. The bot announces
every milestone for tracked players. Records with `type=begin` use the
`started` template. Each new milestones feed starts at the end of its log.

To copy selected milestones to main, add `milestone_highlight` at the top
level of the TOML file, before any section header.

```toml
milestone_highlight = [
    { type = "br.end", milestone = { contains = "Elven Halls" } },
    { type = "br.end", milestone = { contains = "Realm of Zot" } },
]
```

All conditions in a rule must match. Any matching rule adds one copy to main,
even if several rules match the same record. A plain string matches the entire
log field, and `{ contains = "text" }` matches part of its value. Both are
case-sensitive. A missing field fails the condition. Rules can match any
field from the milestones log, including `type = "begin"` for game starts.
An omitted or empty rule list sends only wins to main.

Templates use named Python format fields drawn from the log, plus `{server}`.
Values are strings. The `{dur}` field formats elapsed seconds as
`HH:MM:SS` (for example, `01:02:03`), with hours continuing past 24.
An optional field such
as `{god| of %s}` adds its text only when `god` is present and nonempty.
Missing required fields are reported to the journal. Discord mentions are disabled.

Set `banner` under `[templates]` to post startup text in the aux channel. Omit it or leave it blank for a silent startup. The banner supports
Discord Markdown and is sent as written. If Discord is temporarily
unavailable, the bot retries while the daemon is running.

### Milestone template overrides

Add override tables after the existing values in `[templates]`. Each
`match` uses the same conditions as `milestone_highlight`.

```toml
[[templates.milestone_override]]
match = { type = "br.end", milestone = { contains = "Elven Halls" } }
template = "**{name}** reached the final floor of the Elven Halls ({place})."

[[templates.milestone_override]]
match = { type = "br.end" }
template = "{name} reached the final floor of a branch ({place})."
```

The first matching override wins. Put specific rules before broader ones.
When no rule matches, starts use `started` and other milestones use
`milestone`. A rule can match `type = "begin"` to override a start.
The selected template supplies the wording in every destination channel.
`milestone_highlight` still controls which milestones go to main.

## Run under systemd

On a system with Python 3.11+ at `/usr/bin/python3`, run these commands from
the repository root. Create the service account once.

```sh
sudo useradd --system --user-group --no-create-home --shell /usr/sbin/nologin teamsplatbot
sudo install -D -m 0644 teamsplatbot.py /opt/teamsplatbot/teamsplatbot.py
sudo install -d -m 0750 -o root -g teamsplatbot /etc/teamsplatbot
sudo install -m 0640 -o root -g teamsplatbot config.example.toml /etc/teamsplatbot/config.toml
sudoedit /etc/teamsplatbot/config.toml
sudo -u teamsplatbot /usr/bin/python3 /opt/teamsplatbot/teamsplatbot.py --check-config
sudo install -m 0644 teamsplatbot.service /etc/systemd/system/teamsplatbot.service
sudo systemctl daemon-reload
sudo systemctl enable --now teamsplatbot.service
journalctl -u teamsplatbot.service -f
```

systemd creates the state directory at `/var/lib/teamsplatbot`. Run only one
daemon per state file. On every start, each feed begins at the end of its log
as of its first successful check. The bot skips events already in the log and
discards any announcements still queued from the previous run.

While the daemon is running, SQLite commits each source offset together with
its queued announcements. Temporary Discord failures are retried. An HTTP 400
response is logged and the rejected message is discarded.
