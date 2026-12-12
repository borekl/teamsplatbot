"""Announce Dungeon Crawl Stone Soup games and milestones to Discord."""

import argparse
import json
import logging
import re
import signal
import sqlite3
import time
import tomllib
from contextlib import closing
from http.client import HTTPException
from pathlib import Path
from string import Formatter
from threading import Event
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

LOG = logging.getLogger("teamsplatbot")
CHUNK_SIZE = 256 * 1024
TIMEOUT = 15
FIELD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)")
SCHEMA = """
CREATE TABLE IF NOT EXISTS cursors (
    server TEXT, url TEXT, offset INTEGER NOT NULL,
    partial BLOB NOT NULL, skip_first INTEGER NOT NULL,
    PRIMARY KEY (server, url)
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY, channel TEXT NOT NULL, content TEXT NOT NULL
);
"""


def parse_record(line):
    fields = {}
    # Doubled colons encode literal colons within a field.
    for field in xlog_fields(line):
        key, separator, value = field.partition("=")
        if not separator or not FIELD.fullmatch(key) or key in fields:
            raise ValueError("invalid log field")
        fields[key] = value
    return fields


def xlog_fields(line):
    start = 0
    for match in re.finditer(r"::|:", line):
        if match.group() == ":":
            yield line[start:match.start()].replace("::", ":")
            start = match.end()
    yield line[start:].replace("::", ":")


def compile_template(template):
    parts = []
    for literal, field, spec, conversion in Formatter().parse(template):
        if field is not None and "|" in field and spec:
            field, spec = f"{field}:{spec}", ""
        parts.append((literal, field, spec, conversion))
        if field is None:
            continue
        name, optional, pattern = field.partition("|")
        if not FIELD.fullmatch(name) or "{" in spec or "}" in spec:
            raise ValueError("invalid template placeholder")
        if optional and (spec or conversion or (pattern and pattern.count("%s") != 1)):
            raise ValueError("optional placeholders require one %s or an empty suffix")
        if not optional:
            # Values from xlog are strings.
            ("{" + field + ("!" + conversion if conversion else "") +
             (":" + spec if spec else "") + "}").format_map({field: ""})
    return parts


def render(parts, fields):
    output = []
    formatter = Formatter()
    for literal, field, spec, conversion in parts:
        output.append(literal)
        if field is None:
            continue
        name, optional, pattern = field.partition("|")
        if optional:
            value = fields.get(name)
            if value:
                output.append(pattern.replace("%s", value))
        else:
            output.append(formatter.format_field(formatter.convert_field(fields[name], conversion), spec))
    return "".join(output)


def validate_milestone_rule(rule, label):
    if not isinstance(rule, dict) or not rule:
        raise ValueError(f"{label} must be a nonempty table")
    for key, condition in rule.items():
        if not FIELD.fullmatch(key):
            raise ValueError(f"{label} has an invalid field name")
        if isinstance(condition, str):
            continue
        if (isinstance(condition, dict) and condition.keys() == {"contains"}
                and isinstance(condition["contains"], str) and condition["contains"]):
            continue
        raise ValueError(
            f"{label}, field {key}: expected a string or a table with a nonempty contains string"
        )


def matches_milestone_rule(fields, rule):
    return all(
        key in fields and (
            fields[key] == condition if isinstance(condition, str)
            else condition["contains"] in fields[key]
        )
        for key, condition in rule.items()
    )


def compile_milestone_overrides(entries):
    if not isinstance(entries, list):
        raise ValueError("templates.milestone_override must be an array of tables")
    overrides = []
    for index, entry in enumerate(entries, 1):
        label = f"templates.milestone_override entry {index}"
        if not isinstance(entry, dict) or entry.keys() != {"match", "template"}:
            raise ValueError(f"{label} must have match and template keys")
        validate_milestone_rule(entry["match"], f"{label} match")
        template = entry["template"]
        if not isinstance(template, str) or not template.strip():
            raise ValueError(f"{label} template must be a nonempty string")
        try:
            parts = compile_template(template)
        except ValueError as error:
            raise ValueError(f"{label}: {error}") from error
        overrides.append((entry["match"], parts))
    return overrides


def load_config(path):
    with open(path, "rb") as source:
        config = tomllib.load(source)
    players = config["players"]
    if not isinstance(players, list) or not all(isinstance(p, str) and p.strip() for p in players):
        raise ValueError("players must be a list of account names")
    interval = config.get("poll_interval_seconds", 60)
    if type(interval) is not int or interval < 1:
        raise ValueError("poll_interval_seconds must be a positive integer")
    discord = config["discord"]
    aux_key = "aux_channel_id" if "aux_channel_id" in discord else "channel_id"
    aux_channel = discord[aux_key]
    main_channel = discord.get("main_channel_id")
    token = discord["token"]
    channel_keys = [aux_key]
    if "main_channel_id" in discord:
        channel_keys.append("main_channel_id")
    for key in channel_keys:
        channel = discord[key]
        if not isinstance(channel, str) or not re.fullmatch(r"[1-9][0-9]*", channel):
            raise ValueError(f"discord.{key} must be a quoted Discord channel ID")
    if aux_channel == main_channel:
        raise ValueError("Discord main and aux channels must be distinct")
    discord["aux_channel_id"] = aux_channel
    if not isinstance(token, str) or not token or any(c.isspace() for c in token):
        raise ValueError("discord.token must be a nonempty token without whitespace")
    servers = config["servers"]
    if not isinstance(servers, dict) or not servers:
        raise ValueError("configure at least one source server")
    feeds = []
    for server, source in servers.items():
        if not re.fullmatch(r"[A-Z]{3,4}", server):
            raise ValueError("server entries require a three- or four-letter code")
        if source.get("milestones_log_url") == source["game_log_url"]:
            raise ValueError(f"{server} requires distinct game and milestones log URLs")
        for key in ("game_log_url", "milestones_log_url"):
            if key not in source:
                continue
            url = source[key]
            parsed = urlsplit(url)
            if parsed.scheme != "https" or not parsed.hostname:
                raise ValueError(f"{server}.{key} must be an HTTPS URL")
            feeds.append((server, key, url))
    events = ["died", "won"]
    if any(key == "milestones_log_url" for _, key, _ in feeds):
        events.extend(("started", "milestone"))
    rules = config.get("milestone_highlight", [])
    if not isinstance(rules, list):
        raise ValueError("milestone_highlight must be an array of rules")
    for index, rule in enumerate(rules, 1):
        validate_milestone_rule(rule, f"milestone_highlight rule {index}")
    config["milestone_highlight"] = rules
    config["feeds"] = feeds
    config["players"] = {p.casefold() for p in players}
    config["poll_interval_seconds"] = interval
    templates = config["templates"]
    config["milestone_overrides"] = compile_milestone_overrides(templates.get("milestone_override", []))
    banner = templates.get("banner", "")
    if not isinstance(banner, str):
        raise ValueError("templates.banner must be a string")
    if len(banner.encode("utf-16-le")) // 2 > 2000:
        raise ValueError("templates.banner exceeds Discord's message length limit")
    config["banner"] = banner if banner.strip() else None
    config["templates"] = {
        event: compile_template(templates[event]) for event in events
    }
    return config


def range_read(url, requested_range, offset=None):
    """Read the initial tail byte or the next bounded block."""
    request = Request(url, headers={"Range": requested_range, "Accept-Encoding": "identity"})
    try:
        response = urlopen(request, timeout=TIMEOUT)
    except HTTPError as error:
        with error:
            if error.code != 416:
                raise
            end = error.headers.get("Content-Range", "")
        match = re.fullmatch(r"bytes \*/(\d+)", end)
        if match:
            size = int(match[1])
        elif offset is not None:
            # CXC can return 416 at EOF without a Content-Range header.
            _, size = range_read(url, "bytes=-1")
        else:
            raise
        if size < (offset or 0):
            raise ValueError(f"log size {size} is below saved offset {offset}") from error
        if match and size != (offset or 0):
            raise
        # The log may have grown between the failed request and the tail probe.
        # Leave the cursor untouched and read any new bytes on the next poll.
        return b"", size
    with response:
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise ValueError("log server returned an encoded response")
        if response.status == 200:
            if offset is None:
                total, last = 0, b""
                while block := response.read(CHUNK_SIZE):
                    total += len(block)
                    last = block[-1:]
                return last, total
            remaining = offset
            while remaining:
                block = response.read(min(remaining, CHUNK_SIZE))
                if not block:
                    raise ValueError("log is shorter than its saved offset")
                remaining -= len(block)
            return response.read(CHUNK_SIZE), offset
        match = CONTENT_RANGE.fullmatch(response.headers.get("Content-Range", ""))
        if response.status != 206 or not match:
            raise ValueError("invalid log range response")
        start, end, size = map(int, match.groups())
        length = end - start + 1
        if not 0 < length <= CHUNK_SIZE or end >= size:
            raise ValueError("invalid log range bounds")
        if offset is None and (length != 1 or end + 1 != size):
            raise ValueError("invalid initial log range")
        if offset is not None and start != offset:
            raise ValueError("log range starts at the wrong offset")
        data = response.read(length + 1)
        if len(data) != length:
            raise ValueError("incomplete log range response")
        return data, size


def announcement(raw, server, config, feed="game_log_url"):
    fields = parse_record(raw.rstrip(b"\r").decode("utf-8"))
    classification = "type" if feed == "milestones_log_url" else "ktyp"
    name, outcome = fields["name"], fields[classification]
    if not name or not outcome:
        raise ValueError(f"empty player name or {classification}")
    if name.casefold() not in config["players"]:
        return None
    if feed == "milestones_log_url":
        event = "started" if outcome == "begin" else "milestone"
    else:
        if outcome in {"quitting", "leaving"}:
            return None
        event = "won" if outcome == "winning" else "died"
    template = config["templates"][event]
    template_label = event
    send_to_main = event == "won"
    if feed == "milestones_log_url":
        send_to_main = any(
            matches_milestone_rule(fields, rule) for rule in config["milestone_highlight"]
        )
        for index, (rule, override) in enumerate(config["milestone_overrides"], 1):
            if matches_milestone_rule(fields, rule):
                template = override
                template_label = f"milestone override {index}"
                break
    fields["server"] = server
    duration = fields.get("dur", "")
    if duration.isdecimal():
        hours, remainder = divmod(int(duration), 3600)
        minutes, seconds = divmod(remainder, 60)
        fields["dur"] = f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    try:
        content = render(template, fields)
    except KeyError as error:
        raise ValueError(f"{template_label} template missing field {error.args[0]}") from error
    if not content.strip() or len(content.encode("utf-16-le")) // 2 > 2000:
        raise ValueError(f"{template_label} template produced empty or oversized content")
    return send_to_main, content


def poll(db, server, url, config, feed="game_log_url"):
    cursor = db.execute(
        "SELECT offset, partial, skip_first FROM cursors WHERE server=? AND url=?", (server, url)
    ).fetchone()
    if cursor is None:
        last, end = range_read(url, "bytes=-1")
        with db:
            db.execute("INSERT INTO cursors VALUES (?, ?, ?, ?, ?)",
                       (server, url, end, b"", bool(last and last != b"\n")))
        LOG.info("%s %s initialized at byte %d", server, feed, end)
        return
    offset, partial, skip_first = cursor
    block, _ = range_read(url, f"bytes={offset}-{offset + CHUNK_SIZE - 1}", offset)
    if not block:
        return
    *lines, partial = (partial + block).split(b"\n")
    if skip_first:
        if lines:
            lines = lines[1:]
            skip_first = False
        else:
            partial = b""
    discord = config["discord"]
    aux_channel = discord["aux_channel_id"]
    main_channel = discord.get("main_channel_id")
    with db:
        for line in lines:
            try:
                result = announcement(line, server, config, feed)
            except (ValueError, KeyError) as error:
                LOG.warning("%s %s malformed record or announcement: %s", server, feed, error)
                continue
            if result is None:
                continue
            send_to_main, content = result
            channels = [aux_channel]
            if send_to_main and main_channel is not None:
                channels.append(main_channel)
            db.executemany("INSERT INTO outbox(channel, content) VALUES (?, ?)",
                           ((channel, content) for channel in channels))
        db.execute("UPDATE cursors SET offset=?, partial=?, skip_first=? WHERE server=? AND url=?",
                   (offset + len(block), partial, skip_first, server, url))


def post_message(channel, content, token):
    request = Request(
        f"https://discord.com/api/v10/channels/{channel}/messages",
        data=json.dumps({"content": content, "allowed_mentions": {"parse": []}}).encode(),
        headers={"Authorization": f"Bot {token}", "Content-Type": "application/json",
                 "User-Agent": "DiscordBot (https://github.com/borekl/teamsplatbot, 0.1)"},
        method="POST",
    )
    with urlopen(request, timeout=TIMEOUT):
        pass


def deliver(db, token, stop, backoff, startup_message):
    """Send the pending startup message and a bounded batch of game events."""
    messages = db.execute(
        "SELECT id, channel, content FROM outbox ORDER BY id LIMIT 25"
    ).fetchall()
    if startup_message is not None:
        messages.insert(0, (None, *startup_message))
    for message_id, channel, content in messages:
        if stop.is_set():
            break
        label = "startup announcement" if message_id is None else f"queued message {message_id}"
        try:
            post_message(channel, content, token)
        except HTTPError as error:
            with error:
                try:
                    details = json.load(error)
                except (ValueError, HTTPException, OSError):
                    details = {}
                if not isinstance(details, dict):
                    details = {}
                api_code = details.get("code")
                LOG.warning(
                    "Discord returned HTTP %d for %s in channel %s (API code: %s)",
                    error.code, label, channel, api_code if type(api_code) is int else "unavailable",
                )
                if error.code == 429:
                    try:
                        delay = float(details["retry_after"])
                    except (ValueError, TypeError, KeyError):
                        delay = backoff
                    return time.monotonic() + max(1, delay), backoff, startup_message
                if error.code != 400:
                    return time.monotonic() + backoff, min(backoff * 2, 300), startup_message
        except (URLError, OSError, HTTPException):
            LOG.warning("Discord network failure for %s", label)
            return time.monotonic() + backoff, min(backoff * 2, 300), startup_message
        if message_id is None:
            startup_message = None
        else:
            with db:
                db.execute("DELETE FROM outbox WHERE id=?", (message_id,))
        backoff = 1
    return time.monotonic() + 1, backoff, startup_message


def run(db, config, stop):
    # Reinitialize each feed at its current end and discard the previous run's queue.
    with db:
        db.execute("DELETE FROM cursors")
        db.execute("DELETE FROM outbox")

    next_poll = next_delivery = 0
    backoff = 1
    startup_message = None
    if config["banner"] is not None:
        startup_message = (config["discord"]["aux_channel_id"], config["banner"])
    while not stop.is_set():
        if time.monotonic() >= next_delivery:
            next_delivery, backoff, startup_message = deliver(
                db, config["discord"]["token"], stop, backoff, startup_message
            )
        if time.monotonic() >= next_poll:
            for server, feed, url in config["feeds"]:
                if stop.is_set():
                    break
                try:
                    poll(db, server, url, config, feed)
                except (URLError, OSError, HTTPException, ValueError) as error:
                    LOG.warning("%s %s poll failed: %s", server, feed, error)
            next_poll = time.monotonic() + config["poll_interval_seconds"]
        stop.wait(max(0, min(next_poll, next_delivery) - time.monotonic()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("/etc/teamsplatbot/config.toml"))
    parser.add_argument("--state", type=Path, default=Path("/var/lib/teamsplatbot/state.sqlite3"))
    parser.add_argument("--check-config", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        config = load_config(args.config)
    except (OSError, ValueError, TypeError, KeyError) as error:
        # A TOML parser error can include input text. Keep credentials out of logs.
        if isinstance(error, tomllib.TOMLDecodeError):
            parser.error("invalid TOML configuration")
        parser.error(str(error))
    if args.check_config:
        LOG.info("Configuration valid")
        return
    stop = Event()

    def request_stop(_signal, _frame):
        stop.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    with closing(sqlite3.connect(args.state)) as db:
        db.executescript(SCHEMA)
        run(db, config, stop)


if __name__ == "__main__":
    main()
