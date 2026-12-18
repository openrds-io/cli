"""`openrds` command line for the openrds REST API.

    openrds create-db-instance --db-instance-identifier orders --location incus-lab \\
        --db-instance-class db.small --allocated-storage 10 \\
        --master-username app --master-user-password '...' --db-name orders
    openrds wait db-instance-available --db-instance-identifier orders
    openrds describe-db-instances --output table
    openrds create-system-container --system-container-identifier web1 --location localhost \\
        --image ubuntu/24.04 --ssh-public-key-file ~/.ssh/id_ed25519.pub
    openrds open-system-container-console --system-container-identifier web1

Every command goes through the API. The server's own commands (`server`, `worker`, `db`, `hash-token`,
`geoip update`) are `openrds-api`'s, in the openrds-api package.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from typing import Any, Optional

import click

from . import __version__
from . import config as settings
from . import credentials
from .client import OpenRDSClient, OpenRDSClientError

# --------------------------------------------------------------------------
# output
# --------------------------------------------------------------------------
TABLES = {
    "db_instances": ["db_instance_identifier", "team", "location", "status", "db_instance_class", "engine_version",
                     "allocated_storage", "multi_az", "endpoint", "read_replica_source_db_instance_identifier"],
    "db_snapshots": ["db_snapshot_identifier", "team", "db_instance_identifier", "snapshot_type", "status",
                     "allocated_storage", "snapshot_create_time"],
    "db_parameter_groups": ["db_parameter_group_name", "team", "db_parameter_group_family", "description"],
    "parameters": ["parameter_name", "parameter_value", "source", "apply_type", "data_type", "allowed_values"],
    "locations": ["location", "provider", "capabilities", "health"],
    "db_engine_versions": ["engine", "engine_version", "db_parameter_group_family", "default", "locations"],
    "db_extensions": ["name", "preload_library", "preload_required", "create"],
    "orderable_db_instance_options": ["instance_class", "vcpu", "memory_gib", "provider_sku", "multi_az_capable",
                                      "read_replica_capable", "engine_versions", "image_state"],
    "events": ["date", "source_type", "source_identifier", "message"],
    "log_files": ["name", "size", "last_written"],
    "system_containers": ["system_container_identifier", "team", "location", "status", "image", "container_class",
                          "allocated_storage", "endpoint", "login_user"],
    "system_container_snapshots": ["system_container_snapshot_identifier", "team", "system_container_identifier", "status",
                                   "image", "container_class", "allocated_storage", "snapshot_create_time"],
    "workstations": ["name", "keep_hourly", "keep_daily", "keep_monthly", "explicit"],
    "db_engines": ["engine", "label", "port", "admin_user", "db_name", "max_vcpu", "max_memory_gib", "user_data_gib",
                   "supports"],
    "operations": ["operation_id", "kind", "resource", "state", "attempts", "error"],
    "tokens": ["token_id", "token_name", "user_name", "created_at", "expires_at", "last_used_at", "expired"],
    "action_log": ["time", "actor", "kind", "action", "ok", "text", "detail", "ip"],
    "objects": ["key", "size", "last_modified"],
    "teams": ["team_name", "personal", "members", "created_by", "created_at", "customer_type"],
    "usage_lines": ["resource", "kind", "meter", "detail", "quantity", "unit", "cost", "aws_cost"],
    "team_usage": ["team", "customer_type", "plan", "cost", "aws_cost", "saving_pct", "missing_hours"],
    "invoices": ["number", "team", "month", "issued_at", "plan", "cost", "aws_cost", "saving_pct"],
}


def _cell(v: Any) -> str:
    if v is None:
        return "-"
    if isinstance(v, dict):
        if "address" in v and "port" in v:
            return f"{v['address']}:{v['port']}"
        if "ok" in v:
            return "ok" if v["ok"] else f"error: {v.get('error', '')}"
        return ",".join(f"{k}={x}" for k, x in v.items())
    if isinstance(v, list):
        return ",".join(str(x) for x in v) or "-"
    return str(v)


def emit(ctx: click.Context, key: str, data: Any) -> None:
    fmt = ctx.obj["output"]
    if fmt == "json":
        click.echo(json.dumps({key: data}, indent=2, default=str))
        return
    rows = data if isinstance(data, list) else [data]
    cols = TABLES.get(key) or (sorted(rows[0].keys()) if rows and isinstance(rows[0], dict) else [])
    if not isinstance(data, list) and key not in TABLES:
        # single resource: key/value listing
        for k in sorted(data):
            click.echo(f"{k}\t{_cell(data[k])}" if fmt == "text" else f"{k:<44} {_cell(data[k])}")
        return
    if fmt == "text":
        for r in rows:
            click.echo("\t".join(_cell(r.get(c)) for c in cols))
        return
    table = [[c.upper() for c in cols]] + [[_cell(r.get(c)) for c in cols] for r in rows]
    widths = [max(len(row[i]) for row in table) for i in range(len(cols))]
    for row in table:
        click.echo("  ".join(cell.ljust(w) for cell, w in zip(row, widths)).rstrip())


def _parse_kv_list(values: tuple[str, ...], kind: str) -> list[dict]:
    """Accept `Key=a,Value=b` or `a=b` shorthand."""
    out = []
    for v in values:
        if v.startswith(("Key=", "ParameterName=")):
            # split only at a comma that starts a known field, so a value may hold commas (a preload list)
            parts = re.split(r",(?=(?:Key|Value|ParameterName|ParameterValue|ApplyMethod)=)", v)
            out.append(dict(p.split("=", 1) for p in parts if "=" in p))
        elif "=" in v:
            k, val = v.split("=", 1)
            out.append({"Key": k, "Value": val} if kind == "tag" else {"ParameterName": k, "ParameterValue": val})
        else:
            raise click.BadParameter(f"cannot parse {v!r}")
    return out


def tags_opt(values) -> dict:
    return {t["Key"]: t.get("Value", "") for t in _parse_kv_list(values, "tag")}


def params_opt(values) -> list[dict]:
    out = []
    for p in _parse_kv_list(values, "param"):
        item = {"parameter_name": p["ParameterName"], "parameter_value": p["ParameterValue"]}
        if "ApplyMethod" in p:
            item["apply_method"] = p["ApplyMethod"]
        out.append(item)
    return out


def drop_none(**kw) -> dict:
    return {k: v for k, v in kw.items() if v is not None}


# --------------------------------------------------------------------------
# root
# --------------------------------------------------------------------------
class Group(click.Group):
    def invoke(self, ctx):
        try:
            return super().invoke(ctx)
        except OpenRDSClientError as e:
            click.echo(f"An error occurred ({e.code}): {e.message}", err=True)
            sys.exit(254 if e.status >= 400 else 255)


@click.group(cls=Group, context_settings={"help_option_names": ["-h", "--help"], "max_content_width": 110})
@click.option("--endpoint", envvar="OPENRDS_ENDPOINT", default="http://127.0.0.1:8080", show_default=True)
@click.option("--token", envvar="OPENRDS_TOKEN", default=None,
              help="API token (or OPENRDS_TOKEN); else the one `openrds login` kept.")
@click.option("--output", "-o", type=click.Choice(["json", "table", "text"]), envvar="OPENRDS_OUTPUT",
              default="json", show_default=True)
@click.version_option(__version__)
@click.pass_context
def main(ctx, endpoint, token, output):
    """openrds: managed databases on your own servers (PostgreSQL, MariaDB, Oracle and SQL Server), Linux machines and Object
    Storage. Start with `openrds login`."""
    ctx.ensure_object(dict)
    ctx.obj.update(output=output, endpoint=endpoint, token=token)


def client(ctx) -> OpenRDSClient:
    if "client" not in ctx.obj:
        token = ctx.obj["token"] or credentials.load(ctx.obj["endpoint"])
        ctx.obj["client"] = OpenRDSClient(ctx.obj["endpoint"], token, team=ctx.obj.get("team"))
        ctx.obj["client"].s.headers["X-OpenRDS-Client"] = "cli"   # the action log says an action came by the CLI
    return ctx.obj["client"]


ident_opt = click.option("--db-instance-identifier", "ident", required=True)


def _keep_team(ctx, param, value):
    ctx.obj["team"] = value or None   # blank (OPENRDS_TEAM=) is no team
    return value


team_opt = click.option("--team", envvar="OPENRDS_TEAM", expose_value=False, callback=_keep_team,
                        help="The team: a create goes in it, a list shows only its (not a list about one resource, nor a fetch "
                             "by name). Default: OPENRDS_TEAM, else your own team (a create) or all your teams (a list).")

def _location(ctx, param, value):
    """--location, else OPENRDS_LOCATION (click did that), else the config file's; None: the server's default."""
    if value is not None:
        return value
    try:
        return settings.location()
    except settings.ConfigError as e:
        raise click.UsageError(str(e))


# Where a create goes (or which location's options are listed): --location, else OPENRDS_LOCATION, else the
# config file's `location`, else the server's default_location.
location_opt = click.option("--location", envvar="OPENRDS_LOCATION", callback=_location,
                            help="Target location (see describe-locations). Default: OPENRDS_LOCATION, else `location` in "
                                 "~/.config/openrds/config, else the server's default.")


def _location_or_default(ctx, location):
    """A location for a command that needs one in its URL: the one given, else the one the server marks default,
    else the only one there is."""
    if location:
        return location
    locs = client(ctx).describe_locations()
    pick = next((x["location"] for x in locs if x.get("default")), None) or (locs[0]["location"] if len(locs) == 1 else None)
    if not pick:
        raise click.UsageError("no location: give --location, set OPENRDS_LOCATION or `location` in "
                               f"{settings.path()} (one of: {', '.join(x['location'] for x in locs) or 'none'})")
    return pick


# --------------------------------------------------------------------------
# instances
# --------------------------------------------------------------------------


@main.command("create-db-instance")
@team_opt
@ident_opt
@location_opt
@click.option("--db-instance-class", help="Default: db.micro (oracle: db.small, sqlserver: db.medium).")
@click.option("--engine", type=click.Choice(["postgres", "oracle", "mariadb", "sqlserver"]), default="postgres",
              show_default=True,
              help="oracle: Oracle 26ai Free (db.small or db.medium, 20+ GiB, admin, FREEPDB1, port 1521; Oracle keeps at most 12 GB of data). "
                   "mariadb: MariaDB 11.8 (root, port 3306). "
                   "sqlserver: SQL Server 2025 Standard (db.medium and up, 20+ GiB, admin, port 1433).")
@click.option("--accept-license", is_flag=True,
              help="Confirm you accept the engine's license terms (Oracle Free Use Terms; SQL Server's own license).")
@click.option("--engine-version")
@click.option("--allocated-storage", type=int, help="GiB. Default: 10 (oracle: 20, sqlserver: 20).")
@click.option("--master-username", help="Default: dbmaster (oracle: admin, mariadb: root, sqlserver: admin).")
@click.option("--master-user-password", envvar="OPENRDS_MASTER_PASSWORD",
              help="Or OPENRDS_MASTER_PASSWORD; prompted if omitted.")
@click.option("--db-name")
@click.option("--port", type=int, help="Default: 5432 (oracle: 1521, mariadb: 3306, sqlserver: 1433).")
@click.option("--multi-az/--no-multi-az", default=False)
@click.option("--backup-retention-period", type=int, default=2, show_default=True)
@click.option("--db-parameter-group-name")
@click.option("--publicly-accessible/--no-publicly-accessible", default=False,
              help="Publish it on a port of the location's public address: reachable from outside the location's "
                   "network, wherever that address is (a LAN, in most installs).")
@click.option("--deletion-protection/--no-deletion-protection", default=False)
@click.option("--logical-replication/--no-logical-replication", default=None,
              help="wal_level = logical, for change data capture. PostgreSQL only; on unless turned off.")
@click.option("--auto-reboot/--no-auto-reboot", default=None,
              help="Reboot by itself when a change waits for a reboot. PostgreSQL only; off unless turned on.")
@click.option("--tags", multiple=True, help="Key=k,Value=v or k=v (repeatable)")
@click.option("--daily-backup/--no-daily-backup", default=None, help="A daily backup into Object Storage.")
@click.option("--daily-backup-hour-utc", type=click.IntRange(0, 23), help="The daily backup's hour (UTC).")
@click.option("--daily-backup-retention-days", type=click.IntRange(1, 35),
              help="How many days each daily backup is kept (default 3).")
@click.option("--daily-backup-time-zone", help="Your time zone (e.g. America/New_York): daily backups are named, "
              "and their hour shown, in it. Default UTC.")
@click.pass_context
def create_db_instance(ctx, ident, location, master_user_password, tags, **kw):
    if not master_user_password:
        master_user_password = click.prompt("Master user password", hide_input=True, confirmation_prompt=True)
    emit(ctx, "db_instance", client(ctx).create_db_instance(
        db_instance_identifier=ident, location=location, master_user_password=master_user_password,
        tags=tags_opt(tags), **drop_none(**kw)))


@main.command("describe-db-instances")
@team_opt
@click.option("--db-instance-identifier", "ident")
@click.option("--location")
@click.pass_context
def describe_db_instances(ctx, ident, location):
    emit(ctx, "db_instances", client(ctx).describe_db_instances(ident, location))


@main.command("modify-db-instance")
@ident_opt
@click.option("--db-instance-class")
@click.option("--allocated-storage", type=int)
@click.option("--master-user-password")
@click.option("--backup-retention-period", type=int)
@click.option("--db-parameter-group-name")
@click.option("--deletion-protection/--no-deletion-protection", default=None)
@click.option("--logical-replication/--no-logical-replication", default=None,
              help="Applied at once; wal_level waits for a reboot (pending-reboot until then).")
@click.option("--auto-reboot/--no-auto-reboot", default=None,
              help="Reboot by itself when a parameter group or logical replication change waits for a reboot.")
@click.option("--apply-immediately/--no-apply-immediately", default=True, show_default=True)
@click.option("--daily-backup/--no-daily-backup", default=None, help="A daily backup into Object Storage.")
@click.option("--daily-backup-hour-utc", type=click.IntRange(0, 23), help="The daily backup's hour (UTC).")
@click.option("--daily-backup-retention-days", type=click.IntRange(1, 35),
              help="How many days each daily backup is kept (default 3).")
@click.option("--daily-backup-time-zone", help="Your time zone (e.g. America/New_York): daily backups are named, "
              "and their hour shown, in it. Default UTC.")
@click.pass_context
def modify_db_instance(ctx, ident, **kw):
    emit(ctx, "db_instance", client(ctx).modify_db_instance(ident, **drop_none(**kw)))


@main.command("delete-db-instance")
@ident_opt
@click.option("--skip-final-snapshot", is_flag=True)
@click.option("--final-db-snapshot-identifier")
@click.pass_context
def delete_db_instance(ctx, ident, skip_final_snapshot, final_db_snapshot_identifier):
    emit(ctx, "db_instance", client(ctx).delete_db_instance(ident, skip_final_snapshot, final_db_snapshot_identifier))


def _action_cmd(name: str, action: str, doc: str):
    @main.command(name, help=doc)
    @ident_opt
    @click.pass_context
    def _cmd(ctx, ident):
        emit(ctx, "db_instance", client(ctx).instance_action(ident, action))
    return _cmd


_action_cmd("reboot-db-instance", "reboot", "Reboot an instance (applies pending-reboot changes).")
_action_cmd("start-db-instance", "start", "Start a stopped instance.")
_action_cmd("stop-db-instance", "stop", "Stop an instance.")
_action_cmd("promote-read-replica", "promote", "Promote a read replica to a standalone instance.")


@main.command("failover-db-instance")
@ident_opt
@click.option("--target-availability-zone", help="Move the primary to the standby in this zone "
              "(default: the service picks one). Multi-AZ databases only.")
@click.pass_context
def failover_db_instance(ctx, ident, target_availability_zone):
    """Fail a Multi-AZ database over: a standby becomes the primary, and the endpoint follows."""
    emit(ctx, "db_instance", client(ctx).instance_action(ident, "failover",
                                                         target_availability_zone=target_availability_zone))


availability_zone_opt = click.option("--availability-zone", help="A Multi-AZ database's node, by zone; "
                                     "default: the primary's")


@main.command("describe-db-creation-log")
@ident_opt
@click.option("--follow", "-f", is_flag=True, help="Keep reading until the create has ended (about every 2 seconds).")
@click.pass_context
def describe_db_creation_log(ctx, ident, follow):
    """What a database's create printed, step by step: the text itself, unless --output json is given (one read).
    Kept after the create, so a failure can be read later."""
    from click.core import ParameterSource
    c, after = client(ctx), 0
    asked = ctx.find_root().get_parameter_source("output") != ParameterSource.DEFAULT
    if asked and ctx.obj["output"] == "json" and not follow:
        emit(ctx, "creation_log", c.describe_db_creation_log(ident))
        return
    while True:
        got = c.describe_db_creation_log(ident, after)
        click.echo(got["text"], nl=False)
        after = got["next_offset"]
        if not follow or got["done"]:
            return
        time.sleep(2)


@main.command("describe-db-log-files")
@ident_opt
@availability_zone_opt
@click.pass_context
def describe_db_log_files(ctx, ident, **zone):
    """A PostgreSQL database's log files: the one being written, then the weeks before (the oldest compressed)."""
    emit(ctx, "log_files", client(ctx).describe_db_log_files(ident, **zone))


@main.command("download-db-log-file-portion")
@ident_opt
@click.option("--log-file-name", "name", required=True, help="A name from describe-db-log-files.")
@click.option("--before", type=click.IntRange(min=0), help="Read the portion that ends at this byte: a portion's "
              "`start` (in --output json) gives the one before it. Default: the end of the file.")
@click.option("--max-bytes", type=click.IntRange(min=1), help="At most this much [default: 64 KiB; limit: 1 MiB].")
@availability_zone_opt
@click.pass_context
def download_db_log_file_portion(ctx, ident, name, before, max_bytes, **zone):
    """Print the end of a log file, or an earlier portion of it: the text itself, unless --output json is given.
    Whole lines; passwords in ALTER ROLE ... PASSWORD '...' statements are masked."""
    from click.core import ParameterSource
    portion = client(ctx).download_db_log_file_portion(ident, name, before, max_bytes, **zone)
    asked = ctx.find_root().get_parameter_source("output") != ParameterSource.DEFAULT   # json is only the default
    if asked and ctx.obj["output"] == "json":
        emit(ctx, "log_file", portion)
    else:
        click.echo(portion["text"], nl=False)


@main.command("tail-db-log-file")
@ident_opt
@click.option("--lines", type=click.IntRange(min=0), help="Start with this many of the last lines "
              "[default: 200; limit: 2,000].")
@availability_zone_opt
@click.pass_context
def tail_db_log_file(ctx, ident, lines, **zone):
    """Follow a PostgreSQL database's log: its last lines, then each new one as it's written, until Ctrl-C.
    Passwords in ALTER ROLE ... PASSWORD '...' statements are masked."""
    import websocket
    ws = client(ctx).tail_db_log_file(ident, lines, **zone)
    out = sys.stdout.buffer
    try:
        while True:
            opcode, data = ws.recv_data()
            if opcode == websocket.ABNF.OPCODE_CLOSE:
                break
            if opcode == websocket.ABNF.OPCODE_TEXT:
                msg = json.loads(data or b"{}")
                if msg.get("t") == "e":
                    click.echo(msg.get("m", ""), err=True)
                    sys.exit(1)
                if msg.get("t") == "x":
                    break
                continue
            out.write(data)
            out.flush()
    except KeyboardInterrupt:
        pass
    except (websocket.WebSocketException, OSError):
        click.echo("The connection to the API ended.", err=True)
        sys.exit(1)
    finally:
        try:
            ws.close()
        except Exception:  # noqa: BLE001
            pass


@main.command("open-db-instance-console")
@ident_opt
@click.pass_context
def open_db_instance_console(ctx, ident):
    """The database's SQL client in this terminal: psql as the master user (PostgreSQL), mariadb as root (MariaDB),
    SQL*Plus as SYSDBA in the pluggable database (Oracle 26ai Free) or sqlcmd (SQL Server 2025 Standard). No password, client or open
    port needed: it goes through the API."""
    _terminal("open-db-instance-console", lambda cols, rows: client(ctx).open_db_instance_console(ident, cols, rows))


@main.command("create-db-instance-read-replica")
@ident_opt
@click.option("--source-db-instance-identifier", required=True)
@click.option("--db-instance-class")
@click.option("--publicly-accessible/--no-publicly-accessible", default=None)
@click.option("--deletion-protection/--no-deletion-protection", default=False)
@click.option("--auto-reboot/--no-auto-reboot", default=None, help="Reboot by itself when a change waits for one.")
@click.option("--tags", multiple=True)
@click.pass_context
def create_read_replica(ctx, ident, source_db_instance_identifier, tags, **kw):
    emit(ctx, "db_instance", client(ctx).instance_action(
        source_db_instance_identifier, "create-read-replica", db_instance_identifier=ident,
        tags=tags_opt(tags), **drop_none(**kw)))


def _restore_opts(f):
    for opt in reversed([
        click.option("--db-instance-class"),
        click.option("--allocated-storage", type=int),
        click.option("--multi-az/--no-multi-az", default=None),
        click.option("--publicly-accessible/--no-publicly-accessible", default=None),
        click.option("--db-parameter-group-name"),
        click.option("--backup-retention-period", type=int),
        click.option("--deletion-protection/--no-deletion-protection", default=False),
        click.option("--tags", multiple=True),
    ]):
        f = opt(f)
    return f


@main.command("restore-db-instance-from-db-snapshot")
@ident_opt
@click.option("--db-snapshot-identifier", required=True)
@_restore_opts
@click.pass_context
def restore_from_snapshot(ctx, ident, db_snapshot_identifier, tags, **kw):
    emit(ctx, "db_instance", client(ctx).restore_db_instance_from_db_snapshot(
        db_snapshot_identifier, db_instance_identifier=ident, tags=tags_opt(tags), **drop_none(**kw)))


@main.command("restore-db-instance-to-point-in-time")
@click.option("--source-db-instance-identifier", required=True)
@click.option("--target-db-instance-identifier", required=True)
@click.option("--restore-time", help="ISO-8601 UTC timestamp")
@click.option("--use-latest-restorable-time", is_flag=True)
@_restore_opts
@click.pass_context
def restore_pitr(ctx, source_db_instance_identifier, target_db_instance_identifier, restore_time,
                 use_latest_restorable_time, tags, **kw):
    emit(ctx, "db_instance", client(ctx).instance_action(
        source_db_instance_identifier, "restore-to-point-in-time",
        target_db_instance_identifier=target_db_instance_identifier,
        use_latest_restorable_time=use_latest_restorable_time, tags=tags_opt(tags),
        **drop_none(restore_time=restore_time, **kw)))


# --------------------------------------------------------------------------
# snapshots
# --------------------------------------------------------------------------
@main.command("create-db-snapshot")
@click.option("--db-snapshot-identifier", required=True)
@ident_opt
@click.option("--tags", multiple=True)
@click.pass_context
def create_db_snapshot(ctx, db_snapshot_identifier, ident, tags):
    emit(ctx, "db_snapshot", client(ctx).create_db_snapshot(
        db_snapshot_identifier=db_snapshot_identifier, db_instance_identifier=ident, tags=tags_opt(tags)))


@main.command("describe-db-snapshots")
@team_opt
@click.option("--db-snapshot-identifier")
@click.option("--db-instance-identifier", "ident")
@click.option("--snapshot-type", type=click.Choice(["manual", "automated"]))
@click.pass_context
def describe_db_snapshots(ctx, db_snapshot_identifier, ident, snapshot_type):
    emit(ctx, "db_snapshots", client(ctx).describe_db_snapshots(db_snapshot_identifier, ident, snapshot_type))


@main.command("delete-db-snapshot")
@click.option("--db-snapshot-identifier", required=True)
@click.pass_context
def delete_db_snapshot(ctx, db_snapshot_identifier):
    emit(ctx, "db_snapshot", client(ctx).delete_db_snapshot(db_snapshot_identifier))


# --------------------------------------------------------------------------
# object storage
# --------------------------------------------------------------------------
bucket_opt = click.option("--bucket-name", "bucket", required=True)


@main.command("create-bucket")
@team_opt
@bucket_opt
@click.option("--tags", multiple=True, help="Key=k,Value=v or k=v (repeatable)")
@click.pass_context
def create_bucket(ctx, bucket, tags):
    """An S3 compatible bucket in the Object Storage location."""
    emit(ctx, "bucket", client(ctx).create_bucket(bucket, tags_opt(tags)))


@main.command("describe-buckets")
@team_opt
@click.option("--bucket-name", "bucket")
@click.option("--include-managed", is_flag=True, help="Also list openrds's own buckets.")
@click.pass_context
def describe_buckets(ctx, bucket, include_managed):
    emit(ctx, "buckets", client(ctx).describe_buckets(bucket, include_managed))


@main.command("describe-bucket-usage")
@bucket_opt
@click.pass_context
def describe_bucket_usage(ctx, bucket):
    emit(ctx, "usage", client(ctx).describe_bucket_usage(bucket))


@main.command("delete-bucket")
@bucket_opt
@click.pass_context
def delete_bucket(ctx, bucket):
    """Delete an empty bucket."""
    emit(ctx, "bucket", client(ctx).delete_bucket(bucket))


@main.command("create-bucket-key")
@bucket_opt
@click.option("--key-name", required=True)
@click.option("--role", type=click.Choice(["read-write", "read-only"]), default="read-only", show_default=True)
@click.pass_context
def create_bucket_key(ctx, bucket, key_name, role):
    """An access key for a bucket. The secret key is shown this once."""
    emit(ctx, "key", client(ctx).create_bucket_key(bucket, key_name, role))


@main.command("describe-bucket-keys")
@team_opt
@click.option("--bucket-name", "bucket", help="One bucket's keys; every bucket's when left out.")
@click.pass_context
def describe_bucket_keys(ctx, bucket):
    emit(ctx, "keys", client(ctx).describe_bucket_keys(bucket))


@main.command("delete-bucket-key")
@bucket_opt
@click.option("--key-name", required=True)
@click.pass_context
def delete_bucket_key(ctx, bucket, key_name):
    emit(ctx, "result", client(ctx).delete_bucket_key(bucket, key_name))


@main.command("describe-bucket-objects")
@bucket_opt
@click.option("--prefix", default="", help="A folder, e.g. docs/. Left out: the top of the bucket.")
@click.option("--starting-token", help="The next_token of the page before.")
@click.pass_context
def describe_bucket_objects(ctx, bucket, prefix, starting_token):
    """One page of a bucket's objects, one folder at a time: the folders under --prefix come first (keys ending
    in /), then its objects. In json, next_token is there when there is another page."""
    page = client(ctx).list_objects(bucket, prefix, starting_token)
    if ctx.obj["output"] == "json":
        emit(ctx, "listing", {"folders": page["folders"], "objects": page["objects"], "next_token": page.get("next")})
        return
    emit(ctx, "objects", [{"key": f, "size": None, "last_modified": None} for f in page["folders"]] + page["objects"])
    if page.get("next"):
        click.echo(f"more: --starting-token {page['next']}", err=True)


@main.command("delete-bucket-object")
@bucket_opt
@click.option("--key", required=True, help="The object's whole key, e.g. docs/report.pdf.")
@click.pass_context
def delete_bucket_object(ctx, bucket, key):
    emit(ctx, "result", client(ctx).delete_object(bucket, key))


# --------------------------------------------------------------------------
# users (console logins)
# --------------------------------------------------------------------------
@main.command("login")
@click.option("--no-browser", is_flag=True, help="Don't open a browser; just show the link.")
@click.pass_context
def login(ctx, no_browser):
    """Sign in through the console: shows a code and opens the console's approve page, where you sign in (with
    your second step) and check the code matches. The CLI then gets a personal token of its own (30 days), kept in
    the macOS Keychain or ~/.config/openrds/credentials. It never sees your password or codes."""
    import platform
    import time
    import webbrowser
    c = OpenRDSClient(ctx.obj["endpoint"])   # no token yet
    host = platform.node().split(".")[0] or "a computer"
    system = {"Darwin": "macOS"}.get(platform.system(), platform.system())
    start = c.device_start(f"{host} · {system}")
    click.echo(f"Your code: {start['user_code']}\n")
    click.echo(f"Approve it in the console: {start['verification_uri_complete']}")
    if not no_browser:
        webbrowser.open(start["verification_uri_complete"])
    deadline = time.time() + start["expires_in"]
    while time.time() < deadline:
        time.sleep(start["interval"])
        try:
            token = c.device_token(start["device_code"])["token"]
        except OpenRDSClientError as e:
            if e.message_code == "RDS-5084":   # still waiting
                continue
            raise
        where = credentials.save(ctx.obj["endpoint"], token["token"])
        click.echo(f"\nSigned in as {token['user_name']}. The token is kept in {where}; it expires on "
                   f"{token['expires_at'][:10]}.")
        return
    raise click.ClickException("the code expired before it was approved; run `openrds login` again")


@main.command("logout")
@click.pass_context
def logout(ctx):
    """Revokes the token `openrds login` kept for --endpoint, and forgets it."""
    token = credentials.load(ctx.obj["endpoint"])
    if not token:
        click.echo("Not signed in with `openrds login` here.")
        return
    c = OpenRDSClient(ctx.obj["endpoint"], token)
    try:
        me = c.whoami()
        if me.get("token"):
            c.delete_token(me["token"]["token_id"])
    except OpenRDSClientError:
        pass   # expired or revoked already: forgetting it is all that's left
    credentials.forget(ctx.obj["endpoint"])
    click.echo("Signed out.")


@main.command("whoami")
@click.pass_context
def whoami(ctx):
    """Whose token OPENRDS_TOKEN is: a user's personal token (made on My account in the console), or a config
    token from api.tokens."""
    me = client(ctx).whoami()
    if ctx.obj["output"] != "json":   # flat, for the key/value listing
        u, t = me.get("user") or {}, me.get("token") or {}
        teams = {"teams": sorted(me["teams"]), "default_team": me.get("default_team")} if "teams" in me else {}
        me = {"principal": me["principal"], "kind": me["kind"], "admin": me["admin"], **teams,
              **({"user_name": u["user_name"], "role": u["role"], "email": u.get("email")} if u else {}),
              **({"token_name": t["token_name"], "expires_at": t["expires_at"]} if t else {})}
    emit(ctx, "whoami", me)


@main.command("create-token")
@click.option("--token-name", required=True)
@click.option("--days", type=click.IntRange(1, 365), help="It stops working after this many days.  [default: 90]")
@click.pass_context
def create_token(ctx, token_name, days):
    """A new personal token for the user whose token this is. The token itself is shown now and never again.
    Needs a personal token (OPENRDS_TOKEN); the first one is made on My account in the console."""
    emit(ctx, "token", client(ctx).create_token(token_name, days))


@main.command("describe-tokens")
@click.pass_context
def describe_tokens(ctx):
    """Your personal tokens: when each was made, last used and stops working. Never the tokens themselves."""
    emit(ctx, "tokens", client(ctx).describe_tokens())


@main.command("delete-token")
@click.option("--token-id", required=True, help="From describe-tokens, e.g. pat-1a2b3c4d5e6f.")
@click.pass_context
def delete_token(ctx, token_id):
    """Revoke one of your personal tokens; it stops working at once."""
    emit(ctx, "token", client(ctx).delete_token(token_id))


@main.command("add-user")
@click.argument("name")
@click.option("--password", help="Their password; prompted for (twice) with --admin when left out.")
@click.option("--no-password", is_flag=True, help="No password: they create one from the console's sign-in page "
              "(with --email), or sign in with Google.")
@click.option("--admin", is_flag=True, help="An administrator: manages users and sees the whole action log.")
@click.option("--email", help="Their email: they sign in with it (and a password), or with that Google account.")
@click.pass_context
def add_user(ctx, name, password, no_password, admin, email):
    """A user who can sign in to the console. With --email and no password, they choose their own password on the
    sign-in page (confirming the email) or continue with Google. Either way, password sign-ins need a second step,
    which they set up at their first sign-in."""
    if admin and not password and not no_password and not email:
        password = click.prompt("Password", hide_input=True, confirmation_prompt=True)
    if not password and not email:
        raise click.UsageError("a user needs --email or --password to sign in")
    emit(ctx, "user", client(ctx).create_user(name, None if no_password else password,
                                              "admin" if admin else None, email))


@main.command("modify-user")
@click.argument("name")
@click.option("--role", type=click.Choice(["admin", "user"]))
@click.option("--email", help="The user's Google account; an empty string removes it.")
@click.option("--enable/--disable", "enabled", default=None)
@click.pass_context
def modify_user(ctx, name, role, email, enabled):
    """Change a console user's role, email or whether they can sign in."""
    emit(ctx, "user", client(ctx).modify_user(name, **drop_none(role=role, email=email, enabled=enabled)))


@main.command("unlock-user")
@click.argument("name")
@click.pass_context
def unlock_user(ctx, name):
    """Let a user locked after too many failed passwords sign in again now."""
    emit(ctx, "user", client(ctx).unlock_user(name))


@main.command("describe-sign-in-attempts")
@click.option("--user", help="Only this user's attempts.")
@click.option("--failed", "ok", flag_value=False, default=None, help="Only failed attempts.")
@click.option("--succeeded", "ok", flag_value=True, help="Only successful attempts.")
@click.option("--max-items", "limit", type=int, default=25, show_default=True)
@click.option("--offset", type=int, default=0)
@click.pass_context
def describe_sign_in_attempts(ctx, user, ok, limit, offset):
    """Console sign-in attempts, newest first: who, how, whether it worked and why not, and where from."""
    emit(ctx, "sign_in_attempts", client(ctx).describe_sign_in_attempts(user, ok, limit, offset)["sign_in_attempts"])


@main.command("remove-second-step")
@click.argument("name")
@click.option("--method", type=click.Choice(["totp", "sms"]), required=True,
              help="totp: the authenticator app; sms: text messages.")
@click.pass_context
def remove_second_step(ctx, name, method):
    """Remove a user's authenticator app or text messages: an administrator resetting a lost phone (the user sets
    one up again at the next sign-in), or your own when you have another."""
    emit(ctx, "user", client(ctx).remove_second_step(name, method))


@main.command("new-recovery-codes")
@click.pass_context
def new_recovery_codes(ctx):
    """New recovery codes for you; the old ones stop working. Shown now and never again."""
    emit(ctx, "recovery_codes", client(ctx).new_recovery_codes())


@main.command("describe-users")
@click.pass_context
def describe_users(ctx):
    emit(ctx, "users", client(ctx).describe_users())


@main.command("set-password")
@click.argument("name")
@click.password_option(help="Prompted for (twice) when left out.")
@click.pass_context
def set_password(ctx, name, password):
    """Change a console user's password."""
    emit(ctx, "user", client(ctx).set_user_password(name, password))


@main.command("delete-user")
@click.argument("name")
@click.pass_context
def delete_user(ctx, name):
    emit(ctx, "result", client(ctx).delete_user(name))


# --------------------------------------------------------------------------
# teams
# --------------------------------------------------------------------------
team_name_opt = click.option("--team-name", "name", required=True)
member_opt = click.option("--user-name", "user", required=True)


@main.command("create-team")
@team_name_opt
@click.pass_context
def create_team(ctx, name):
    """A shared team, with nobody in it yet. Administrators only."""
    emit(ctx, "team", client(ctx).create_team(name))


@main.command("modify-team")
@team_name_opt
@click.option("--customer-type", type=click.Choice(["early-adopter", "reference", "standard"]),
              help="What the team is billed as: its price plan.")
@click.pass_context
def modify_team(ctx, name, customer_type):
    """Change a team: its customer type. Administrators only."""
    emit(ctx, "team", client(ctx).modify_team(name, customer_type=customer_type))


@main.command("describe-teams")
@click.option("--team-name", "name", help="One team; else every team you can see.")
@click.pass_context
def describe_teams(ctx, name):
    """Your teams, with who is in each (an administrator sees every team)."""
    emit(ctx, "teams", client(ctx).describe_teams(name))


month_opt = click.option("--month", help="YYYY-MM.  [default: this month]")
plan_opt = click.option("--plan", help="Price it under this plan instead (early-adopter, reference, standard, "
                                       "aws-rds). Administrators only.")


def _money(x: float) -> str:
    """Dollars to the cent; an amount under half a cent but more than nothing is "<$0.01", not "$0.00"."""
    return "<$0.01" if 0 < x < 0.005 else f"${x:.2f}"


@main.command("describe-usage")
@team_opt
@month_opt
@plan_opt
@click.pass_context
def describe_usage(ctx, month, plan):
    """A team's month of usage (--team, else your own team), priced under its plan beside the same on AWS RDS."""
    u = client(ctx).describe_usage(team=ctx.obj.get("team"), month=month, plan=plan)
    if ctx.obj["output"] == "json":
        emit(ctx, "usage", u)
        return
    emit(ctx, "usage_lines", u["lines"])
    if ctx.obj["output"] == "text":   # text is for scripts: the lines alone
        return
    t = u["totals"]
    pct = int(t.get("saving_pct") or 0)
    saving = f"  you save {pct}%" if pct > 0 else ""
    click.echo(f"\n{u['team']} {u['month']} ({u['plan']}): Total: {_money(t['cost'])}  "
               f"AWS RDS: {_money(t['aws_cost'])} for {_money(t['compared_cost'])} of it{saving}")
    e = len(u.get("estimated_hours") or [])
    if e:
        click.echo(f"{e} hour{'s were' if e != 1 else ' was'} estimated from the hours around "
                   f"{'them' if e != 1 else 'it'}.")
    click.echo(f"AWS RDS: {u['aws']['region']} on-demand, Single-AZ, prices checked {u['aws']['checked_at']}.")


@main.command("describe-team-usage")
@month_opt
@plan_opt
@click.pass_context
def describe_team_usage(ctx, month, plan):
    """Every team's month in totals, each under its own plan (or --plan). Administrators only."""
    u = client(ctx).describe_team_usage(month=month, plan=plan)
    if ctx.obj["output"] == "json":
        emit(ctx, "usage", u)
    else:
        emit(ctx, "team_usage", u["teams"])


@main.command("describe-invoices")
@team_opt
@month_opt
@click.option("--all", "all_teams", is_flag=True, help="Every team's invoices. Administrators only.")
@click.pass_context
def describe_invoices(ctx, month, all_teams):
    """A team's sample invoices (--team, else your own team), newest first, and the month so far as a draft. Nothing is
    charged: they show what the usage would cost beside the same on AWS RDS."""
    out = client(ctx).describe_invoices(team=ctx.obj.get("team"), month=month, all_teams=all_teams)
    if ctx.obj["output"] == "json":
        emit(ctx, "invoices", out)
        return
    draft = out.get("draft")
    rows = ([{**draft, "number": "draft"}] if draft and not month else []) + out["invoices"]
    emit(ctx, "invoices", rows)


@main.command("describe-invoice")
@click.argument("number")
@team_opt
@click.pass_context
def describe_invoice(ctx, number):
    """One sample invoice by NUMBER (INV-202612-0001), or `draft` for the month so far, with its lines. Nothing is
    due: it is a sample."""
    inv = client(ctx).describe_invoice(number, team=ctx.obj.get("team"))
    if ctx.obj["output"] == "json":
        emit(ctx, "invoice", inv)
        return
    emit(ctx, "usage_lines", inv["doc"]["lines"])
    if ctx.obj["output"] == "text":   # text is for scripts: the lines alone
        return
    doc, t = inv["doc"], inv["doc"]["totals"]
    pct = int(t.get("saving_pct") or 0)
    click.echo(f"\n{inv['number'] or 'Draft'}: {inv['team']} {inv['month']} ({inv['plan']}): Total: "
               f"{_money(t['cost'])}  AWS RDS: {_money(t['aws_cost'])} for {_money(t['compared_cost'])} of it"
               + (f"  you save {pct}%" if pct > 0 else ""))
    p = doc.get("projection")
    if p:
        click.echo(f"A full month at the current usage (the last {p['window']['hours']} hours, scaled to 730): "
                   f"{_money(p['totals']['cost'])}  AWS RDS: {_money(p['totals']['aws_cost'])}")
    e = len(doc.get("estimated_hours") or [])
    if e:
        click.echo(f"{e} hour{'s were' if e != 1 else ' was'} estimated from the hours around "
                   f"{'them' if e != 1 else 'it'}.")
    click.echo(f"AWS RDS: {doc['aws']['region']} on-demand, Single-AZ, prices checked {doc['aws']['checked_at']}.")
    click.echo("This is a sample invoice from OpenRDS IO. It shows what this usage would cost; nothing is charged or due.")


@main.command("run-invoice-pass")
@click.option("--as-of", help="The time to run it as of, in UTC, e.g. 2027-01-02T03:00:00Z (default: now).")
@click.pass_context
def run_invoice_pass(ctx, as_of):
    """Dev and lab installs only (testing: clock: true in openrds.yaml): run the month-end invoice pass as of another
    time, to see a month's invoices issued without waiting. Administrators only."""
    emit(ctx, "invoice_pass", client(ctx).run_invoice_pass(as_of))


@main.command("describe-billing")
@team_opt
@click.pass_context
def describe_billing(ctx):
    """A team's free credits and this month's spend (--team, else your own team), its card, tier and state."""
    b = client(ctx).describe_billing(team=ctx.obj.get("team"))
    if ctx.obj["output"] != "table":
        emit(ctx, "billing", b)
        return
    c, mo = b["credits"], b["month"]
    click.echo(f"{b['team']}: {b['state']}" + (f" ({b['reason']})" if b.get("reason") else ""))
    click.echo(f"Free credits: {_money(c['left'])} left of {_money(c['granted'])}"
               + (f", expiring {c['expires_at'][:10]}" if c.get("expires_at") else ""))
    limit = f" of {_money(mo['limit'])} without a card" if mo.get("limit") is not None else ""
    click.echo(f"This month ({mo['month']}): {_money(mo['cost'])}{limit}")
    card = b.get("card")
    click.echo(f"Card: {card['brand']} ending {card['last4']}" if card else "Card: none")
    t = b["tier"]
    click.echo(f"Tier: {t['name']}: up to {t['databases']} databases, {t['machines']} machines, "
               f"{t['max_size']} size, {t['max_storage_gib']} GiB")
    if b.get("hold"):
        click.echo(f"On hold since {b['hold']['at']}: running resources were stopped; add a card in the console.")


@main.command("grant-credits")
@click.option("--team-name", "team_name", required=True, help="The team to give credits to.")
@click.option("--amount", type=float, required=True, help="Dollars.")
@click.option("--days", type=int, default=90, show_default=True, help="Days from now until they expire.")
@click.pass_context
def grant_credits(ctx, team_name, amount, days):
    """Give a team free credits. Administrators only."""
    emit(ctx, "grant", client(ctx).grant_credits(team_name, amount, days))


@main.command("remove-card")
@team_opt
@click.pass_context
def remove_card(ctx):
    """Take a team's card off (--team, else your own team). It is back to the no-card limits, and may be put on hold
    at the next hourly check. Cards are added in the console."""
    emit(ctx, "billing_card", client(ctx).remove_card(team=ctx.obj.get("team")))


@main.command("add-test-card")
@click.option("--team-name", "team_name", required=True, help="The team to give the card to.")
@click.option("--last4", default="4242", show_default=True, help="The card's last four digits.")
@click.option("--brand", default="visa", show_default=True)
@click.option("--fingerprint", default=None, help="The same fingerprint on two teams is the same card.")
@click.pass_context
def add_test_card(ctx, team_name, last4, brand, fingerprint):
    """Give a team a card without a browser, as a checked card's callback would. Administrators only, on an install
    whose payment provider is the fake one (dev and labs)."""
    emit(ctx, "event", client(ctx).add_test_card(team_name, last4, brand, fingerprint))


@main.command("run-billing-pass")
@click.pass_context
def run_billing_pass(ctx):
    """Run the hourly billing check now: credits granted, emails sent, teams put on hold or let go. Administrators
    only. Prints each team's state."""
    emit(ctx, "billing_pass", client(ctx).run_billing_pass())


@main.command("delete-team")
@team_name_opt
@click.pass_context
def delete_team(ctx, name):
    """A team that owns nothing. Administrators only."""
    emit(ctx, "result", client(ctx).delete_team(name))


@main.command("add-team-member")
@team_name_opt
@member_opt
@click.pass_context
def add_team_member(ctx, name, user):
    """Put a user in a shared team. Administrators only."""
    emit(ctx, "team", client(ctx).add_team_member(name, user))


@main.command("remove-team-member")
@team_name_opt
@member_opt
@click.pass_context
def remove_team_member(ctx, name, user):
    """Take a user out of a shared team. Administrators only."""
    emit(ctx, "team", client(ctx).remove_team_member(name, user))


# --------------------------------------------------------------------------
# secrets: ssh keys
# --------------------------------------------------------------------------
key_opt = click.option("--ssh-key-name", "name", required=True)


@main.command("import-ssh-key")
@team_opt
@key_opt
@click.option("--public-key-file", type=click.File("r"), required=True, help="an OpenSSH public key, e.g. ~/.ssh/id_ed25519.pub")
@click.option("--description", default="")
@click.pass_context
def import_ssh_key(ctx, name, public_key_file, description):
    emit(ctx, "ssh_key", client(ctx).import_ssh_key(name, public_key_file.read(), description))


@main.command("create-ssh-key")
@team_opt
@key_opt
@click.option("--private-key-file", type=click.Path(dir_okay=False),
              help="Write the private key here (mode 0600); without it the private key is printed once.")
@click.option("--description", default="")
@click.pass_context
def create_ssh_key(ctx, name, private_key_file, description):
    """A new ED25519 key pair. Only the public key is stored: save the private key now."""
    import os
    if private_key_file and os.path.exists(private_key_file):
        raise click.UsageError(f"{private_key_file} already exists; choose another file")
    k = client(ctx).generate_ssh_key(name, description)
    if private_key_file:
        fd = os.open(private_key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(k.pop("private_key"))
        k["private_key_file"] = private_key_file
    emit(ctx, "ssh_key", k)


@main.command("describe-ssh-keys")
@team_opt
@click.option("--ssh-key-name", "name")
@click.pass_context
def describe_ssh_keys(ctx, name):
    emit(ctx, "ssh_keys", client(ctx).describe_ssh_keys(name))


@main.command("modify-ssh-key")
@key_opt
@click.option("--description", required=True)
@click.pass_context
def modify_ssh_key(ctx, name, description):
    emit(ctx, "ssh_key", client(ctx).modify_ssh_key(name, description))


@main.command("delete-ssh-key")
@key_opt
@click.pass_context
def delete_ssh_key(ctx, name):
    emit(ctx, "result", client(ctx).delete_ssh_key(name))


# --------------------------------------------------------------------------
# parameter groups
# --------------------------------------------------------------------------
pg_opt = click.option("--db-parameter-group-name", "name", required=True)


@main.command("create-db-parameter-group")
@team_opt
@pg_opt
@click.option("--db-parameter-group-family", required=True, help="e.g. postgres19")
@click.option("--description", default="")
@click.option("--tags", multiple=True)
@click.pass_context
def create_pg(ctx, name, db_parameter_group_family, description, tags):
    emit(ctx, "db_parameter_group", client(ctx).create_db_parameter_group(
        db_parameter_group_name=name, db_parameter_group_family=db_parameter_group_family,
        description=description, tags=tags_opt(tags)))


@main.command("describe-db-parameter-groups")
@team_opt
@click.option("--db-parameter-group-name", "name")
@click.pass_context
def describe_pgs(ctx, name):
    emit(ctx, "db_parameter_groups", client(ctx).describe_db_parameter_groups(name))


@main.command("describe-db-parameters")
@pg_opt
@click.option("--source", type=click.Choice(["user", "engine-default"]))
@click.pass_context
def describe_params(ctx, name, source):
    emit(ctx, "parameters", client(ctx).describe_db_parameters(name, source))


@main.command("modify-db-parameter-group")
@pg_opt
@click.option("--parameters", multiple=True, required=True,
              help="ParameterName=x,ParameterValue=y,ApplyMethod=immediate|pending-reboot  or  x=y (repeatable)")
@click.pass_context
def modify_pg(ctx, name, parameters):
    emit(ctx, "db_parameter_group", client(ctx).modify_db_parameter_group(name, params_opt(parameters)))


@main.command("reset-db-parameter-group")
@pg_opt
@click.option("--reset-all-parameters", is_flag=True)
@click.option("--parameter-name", "names", multiple=True)
@click.pass_context
def reset_pg(ctx, name, reset_all_parameters, names):
    emit(ctx, "db_parameter_group", client(ctx).reset_db_parameter_group(name, reset_all_parameters, list(names)))


@main.command("delete-db-parameter-group")
@pg_opt
@click.pass_context
def delete_pg(ctx, name):
    emit(ctx, "result", client(ctx).delete_db_parameter_group(name))


# --------------------------------------------------------------------------
# system containers
# --------------------------------------------------------------------------
sc_opt = click.option("--system-container-identifier", "ident", required=True)
scsnap_opt = click.option("--system-container-snapshot-identifier", "sid", required=True)


def _ssh_key(ssh_public_key: Optional[str], ssh_public_key_file: Optional[str]) -> Optional[str]:
    if ssh_public_key and ssh_public_key_file:
        raise click.UsageError("give --ssh-public-key or --ssh-public-key-file, not both")
    if ssh_public_key_file:
        with open(os.path.expanduser(ssh_public_key_file)) as f:
            text = f.read().strip()
        if "PRIVATE KEY" in text:
            raise click.BadParameter("that is a private key: give the .pub file", param_hint="--ssh-public-key-file")
        return text
    return ssh_public_key


def _key_opts(f):
    f = click.option("--ssh-key-name", help="A stored SSH key (see describe-ssh-keys); with --ssh-public-key, just a label.")(f)
    f = click.option("--ssh-public-key-file", type=click.Path(exists=True, dir_okay=False),
                     help="A .pub file, e.g. ~/.ssh/id_ed25519.pub")(f)
    f = click.option("--ssh-public-key", help="One OpenSSH public key line.")(f)
    return f


@main.command("create-system-container")
@team_opt
@sc_opt
@location_opt
@click.option("--image", default="debian/13", show_default=True,
              help="See describe-orderable-container-options.")
@click.option("--container-class", default="sc.micro", show_default=True)
@click.option("--allocated-storage", type=int, default=10, show_default=True, help="GiB")
@_key_opts
@click.option("--deletion-protection/--no-deletion-protection", default=False)
@click.option("--tags", multiple=True, help="Key=k,Value=v or k=v (repeatable)")
@click.pass_context
def create_system_container(ctx, ident, ssh_public_key, ssh_public_key_file, tags, **kw):
    """A general-purpose Linux box: the image's user, your SSH key, passwordless sudo."""
    body = drop_none(system_container_identifier=ident, ssh_public_key=_ssh_key(ssh_public_key, ssh_public_key_file),
                     tags=tags_opt(tags), **kw)
    emit(ctx, "system_container", client(ctx).create_system_container(**body))


@main.command("describe-system-containers")
@team_opt
@click.option("--system-container-identifier", "ident")
@click.option("--location")
@click.pass_context
def describe_system_containers(ctx, ident, location):
    emit(ctx, "system_containers", client(ctx).describe_system_containers(ident, location))


@main.command("modify-system-container")
@sc_opt
@click.option("--container-class", help="Changes CPU and memory while it runs.")
@click.option("--allocated-storage", type=int, help="GiB; grow-only.")
@click.option("--deletion-protection/--no-deletion-protection", default=None)
@click.pass_context
def modify_system_container(ctx, ident, **kw):
    emit(ctx, "system_container", client(ctx).modify_system_container(ident, **drop_none(**kw)))


@main.command("delete-system-container")
@sc_opt
@click.option("--final-snapshot-identifier", help="Take a snapshot with this name first; it outlives the machine.")
@click.pass_context
def delete_system_container(ctx, ident, final_snapshot_identifier):
    """Delete a machine; its snapshots are kept."""
    emit(ctx, "system_container", client(ctx).delete_system_container(ident, final_snapshot_identifier))


def _sc_action_cmd(name: str, action: str, doc: str):
    @main.command(name, help=doc)
    @sc_opt
    @click.pass_context
    def _cmd(ctx, ident):
        emit(ctx, "system_container", client(ctx).system_container_action(ident, action))
    return _cmd


_sc_action_cmd("start-system-container", "start", "Start a stopped container.")
_sc_action_cmd("stop-system-container", "stop", "Stop a container.")
_sc_action_cmd("reboot-system-container", "reboot", "Reboot a container.")


@main.command("describe-system-container-metrics")
@sc_opt
@click.option("--period", type=click.Choice(["15m", "1h", "3h"]), default="15m", show_default=True)
@click.pass_context
def describe_system_container_metrics(ctx, ident, period):
    """CPU, memory, storage and network, sampled every 5 s for the last 3 hours."""
    emit(ctx, "metrics", client(ctx).describe_system_container_metrics(ident, period))


@main.command("describe-orderable-container-options")
@location_opt
@click.pass_context
def describe_orderable_containers(ctx, location):
    """The images, container classes and storage limits a location offers."""
    emit(ctx, "orderable_system_container_options",
         client(ctx).describe_orderable_container_options(_location_or_default(ctx, location)))


@main.command("create-system-container-snapshot")
@scsnap_opt
@sc_opt
@click.option("--tags", multiple=True)
@click.pass_context
def create_system_container_snapshot(ctx, sid, ident, tags):
    """A snapshot that outlives its container."""
    emit(ctx, "system_container_snapshot", client(ctx).create_system_container_snapshot(
        system_container_snapshot_identifier=sid, system_container_identifier=ident, tags=tags_opt(tags)))


@main.command("describe-system-container-snapshots")
@team_opt
@click.option("--system-container-snapshot-identifier", "sid")
@click.option("--system-container-identifier", "ident")
@click.pass_context
def describe_system_container_snapshots(ctx, sid, ident):
    emit(ctx, "system_container_snapshots", client(ctx).describe_system_container_snapshots(sid, ident))


@main.command("delete-system-container-snapshot")
@scsnap_opt
@click.pass_context
def delete_system_container_snapshot(ctx, sid):
    emit(ctx, "system_container_snapshot", client(ctx).delete_system_container_snapshot(sid))


@main.command("restore-system-container-from-snapshot")
@scsnap_opt
@click.option("--system-container-identifier", "ident", required=True, help="The new machine's name.")
@click.option("--container-class", help="Default: the snapshot's.")
@click.option("--allocated-storage", type=int, help="GiB, at least the snapshot's. Default: the snapshot's.")
@_key_opts
@click.option("--deletion-protection/--no-deletion-protection", default=False)
@click.option("--tags", multiple=True)
@click.pass_context
def restore_system_container(ctx, sid, ident, ssh_public_key, ssh_public_key_file, tags, **kw):
    """A new container from a snapshot: its files as they were, new host keys, its own SSH port."""
    body = drop_none(system_container_identifier=ident, ssh_public_key=_ssh_key(ssh_public_key, ssh_public_key_file),
                     tags=tags_opt(tags), **kw)
    emit(ctx, "system_container", client(ctx).restore_system_container_from_snapshot(sid, **body))



def _terminal(command: str, open_ws) -> None:
    """Relay this terminal (raw mode, window resizes) to a console websocket until it ends."""
    import select
    import shutil
    import signal
    import termios
    import tty

    import websocket
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise click.UsageError(f"{command} needs a terminal")
    cols, rows = shutil.get_terminal_size()
    ws = open_ws(cols, rows)
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)

    def on_resize(*_):
        c, r = shutil.get_terminal_size()
        try:
            ws.send(json.dumps({"t": "r", "c": c, "r": r}))
        except websocket.WebSocketException:
            pass

    old_winch = signal.signal(signal.SIGWINCH, on_resize)
    note = ""
    tty.setraw(fd)
    try:
        while True:
            ready, _, _ = select.select([fd, ws.sock], [], [])
            if ws.sock in ready:
                opcode, data = ws.recv_data()
                if opcode == websocket.ABNF.OPCODE_CLOSE:
                    break
                if opcode == websocket.ABNF.OPCODE_TEXT:
                    msg = json.loads(data or b"{}")
                    if msg.get("t") == "e":
                        note = msg.get("m", "")
                    if msg.get("t") in ("x", "e"):
                        break
                    continue
                os.write(sys.stdout.fileno(), data)
            if fd in ready:
                keys = os.read(fd, 4096)
                if not keys:
                    break
                ws.send_binary(keys)   # the API takes binary frames as raw input
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        signal.signal(signal.SIGWINCH, old_winch)
        try:
            ws.close(timeout=0.2)
        except Exception:  # noqa: BLE001
            pass
    if note:
        click.echo(note, err=True)


@main.command("open-system-container-console")
@sc_opt
@click.pass_context
def open_system_container_console(ctx, ident):
    """A shell in the machine, in this terminal, as its login user (with sudo). `exit` ends it.

    Needs no SSH key or open port: it goes through the API (the same console as the web console's)."""
    _terminal("open-system-container-console",
              lambda cols, rows: client(ctx).open_system_container_console(ident, cols, rows))


# --------------------------------------------------------------------------
# catalog / misc
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# backups (into Object Storage)
# --------------------------------------------------------------------------
backup_opt = click.option("--backup-identifier", "bid", required=True)


@main.command("create-backup")
@click.option("--db-instance-identifier", "db", required=True,
              help="A PostgreSQL database to back up (pg_dump of its database).")
@click.option("--time-zone", help="Your time zone (e.g. America/New_York), which the backup is named in. Default: "
              "the database's daily backup time zone, else UTC.")
@click.pass_context
def create_backup(ctx, db, time_zone):
    """A database backup into Object Storage, kept until deleted. (Machines have snapshots.)"""
    emit(ctx, "backup", client(ctx).create_backup("db-instance", db, time_zone))


@main.command("describe-backups")
@team_opt
@click.option("--backup-identifier", "bid")
@click.option("--db-instance-identifier", "db", help="Only this database's backups.")
@click.pass_context
def describe_backups(ctx, bid, db):
    emit(ctx, "backups", client(ctx).describe_backups(bid, "db-instance" if db else None, db))


@main.command("restore-db-instance-from-backup")
@backup_opt
@click.option("--db-instance-identifier", "ident", required=True, help="The new database's identifier.")
@click.option("--master-user-password", required=True)
@click.option("--db-instance-class")
@click.option("--allocated-storage", type=int, help="GiB (at least the backup's)")
@click.option("--publicly-accessible/--no-publicly-accessible", default=None)
@click.pass_context
def restore_db_from_backup(ctx, bid, ident, **kw):
    """A new PostgreSQL database from a backup."""
    emit(ctx, "db_instance", client(ctx).restore_db_instance_from_backup(
        bid, **drop_none(db_instance_identifier=ident, **kw)))


@main.command("delete-backup")
@backup_opt
@click.pass_context
def delete_backup(ctx, bid):
    emit(ctx, "backup", client(ctx).delete_backup(bid))


@main.command("describe-worker")
@click.pass_context
def describe_worker(ctx):
    """The server's job worker: its threads, the jobs it is running now, each periodic loop's last and next run
    (daily backups, drift checks, metrics, usage) and each database's next daily backup."""
    emit(ctx, "worker", client(ctx).describe_worker())


@main.command("run-daily-backup-pass")
@click.option("--as-of", help="The time to run it as of, in UTC, e.g. 2026-12-09T03:00:00Z (default: now).")
@click.pass_context
def run_daily_backup_pass(ctx, as_of):
    """Dev and lab installs only (testing: clock: true in openrds.yaml): run the daily backup pass as of another time,
    to watch daily backups being made and expiring without waiting. Administrators only."""
    emit(ctx, "daily_backup_pass", client(ctx).run_daily_backup_pass(as_of))


# LAN pool backups: how many of each workstation's backups the
# pool host's prune job keeps. Administrators only.
ws_opt = click.option("--workstation-name", "name", required=True, help="The workstation, as it backs up to the pool.")


@main.command("describe-lan-pool-workstations")
@click.option("--workstation-name", "name", help="Just this one (one with no retention of its own has the defaults).")
@click.pass_context
def describe_lan_pool_workstations(ctx, name):
    """Each workstation's backup retention on the LAN pool and the prune job's last run, with the defaults."""
    if name:
        emit(ctx, "workstation", client(ctx).describe_lan_pool_workstation(name))
        return
    got = client(ctx).describe_lan_pool_workstations()
    if ctx.obj["output"] == "json":
        click.echo(json.dumps(got, indent=2, default=str))
        return
    emit(ctx, "workstations", got["workstations"])


@main.command("modify-lan-pool-workstation")
@ws_opt
@click.option("--keep-hourly", type=int, help="The newest backup in each of the last N hours (0-720).")
@click.option("--keep-daily", type=int, help="... each of the last N days (0-365).")
@click.option("--keep-monthly", type=int, help="... each of the last N months (0-120).")
@click.pass_context
def modify_lan_pool_workstation(ctx, name, **kw):
    """Set a workstation's backup retention; what's left out keeps its current value (or the default)."""
    keep = drop_none(**kw)
    if not keep:
        raise click.UsageError("Give --keep-hourly, --keep-daily or --keep-monthly.")
    emit(ctx, "workstation", client(ctx).modify_lan_pool_workstation(name, **keep))


@main.command("reset-lan-pool-workstation")
@ws_opt
@click.pass_context
def reset_lan_pool_workstation(ctx, name):
    """Put a workstation's backup retention back to the defaults. Its backups aren't touched."""
    emit(ctx, "workstation", client(ctx).reset_lan_pool_workstation(name))


@main.command("describe-activity")
@team_opt
@click.option("--kind", "kinds", multiple=True, help="cluster, snapshot, container, bucket, user, ...; repeat for "
              "more than one. The API says which kinds there are if this isn't one.")
@click.option("--failed", "ok", flag_value=False, default=None, help="Only changes that were refused.")
@click.option("--succeeded", "ok", flag_value=True, help="Only changes that worked.")
@click.option("--resource-id")
@click.option("--max-items", "limit", type=int, default=25, show_default=True)
@click.option("--offset", type=int, default=0)
@click.pass_context
def describe_activity(ctx, kinds, ok, resource_id, limit, offset):
    """What was changed through the API (console, CLI or scripts), newest first, and by whom."""
    emit(ctx, "activity", client(ctx).describe_activity(list(kinds), ok, resource_id, limit, offset)["activity"])


@main.command("describe-action-log")
@click.option("--kind", "kinds", multiple=True, help="auth (sign-ins and 2FA), cluster, container, user, ...; "
              "repeat for more than one.")
@click.option("--actor", help="Only what this user did.")
@click.option("--failed", "ok", flag_value=False, default=None, help="Only what failed or was refused.")
@click.option("--succeeded", "ok", flag_value=True, help="Only what worked.")
@click.option("--resource-id")
@click.option("--since", help="From this time, e.g. 2026-11-30T00:00:00Z.")
@click.option("--until", help="Before this time.")
@click.option("--max-items", "limit", type=int, default=25, show_default=True)
@click.option("--offset", type=int, default=0)
@click.option("--sort", type=click.Choice(["time", "actor", "action", "ok", "ip", "place"]),
              help="Order by this instead of newest first.")
@click.option("--ascending", is_flag=True, help="With --sort: smallest first (oldest first for time).")
@click.pass_context
def describe_action_log(ctx, kinds, actor, ok, resource_id, since, until, limit, offset, sort, ascending):
    """The action log, newest first: sign-ins and changes, who did them, whether they worked, and why not.
    Administrators see everything; others only their own."""
    emit(ctx, "action_log", client(ctx).describe_action_log(list(kinds), actor, ok, resource_id, since, until, limit,
                                                             offset, sort=sort, desc=not ascending)["action_log"])


@main.command("describe-version")
@click.pass_context
def describe_version(ctx):
    """The API's version at --endpoint, this command's, and the address users reach the install at (when it set one).
    Needs no token."""
    s = client(ctx).describe_server()
    emit(ctx, "version", {"api": s["version"], "cli": __version__,
                          **({"console_url": s["console_url"]} if s.get("console_url") else {})})


@main.command("describe-db-engines")
@click.pass_context
def describe_db_engines(ctx):
    """The database engines, each one's fixed facts (Oracle 26ai Free's port, admin user and limits) and what it
    supports (parameter groups, read replicas, ...)."""
    engines = client(ctx).describe_engines()
    if ctx.obj["output"] != "json":   # a table lists the features each engine has, not every flag
        engines = [{**e, "supports": [k for k, on in (e.get("supports") or {}).items() if on]} for e in engines]
    emit(ctx, "db_engines", engines)


@main.command("describe-locations")
@click.option("--health", is_flag=True, help="Probe each backend.")
@click.pass_context
def describe_locations(ctx, health):
    emit(ctx, "locations", client(ctx).describe_locations(health))


HOSTING = click.Choice(["OPENRDS", "PRIVATE", "AWS", "HETZNER", "OTHER"])


@main.command("describe-location")
@click.option("--location", required=True)
@click.pass_context
def describe_location(ctx, location):
    """One location with its hosts and what is in it (administrators)."""
    emit(ctx, "location", client(ctx).describe_location(location))


@main.command("create-location")
@click.option("--location", required=True, help="Its name: lowercase letters, digits and '-'.")
@click.option("--trust-token", required=True, help="From `incus config trust add openrds-<name>` on the Incus server.")
@click.option("--metro", required=True, help="Where it is: an IATA code (see describe-metros).")
@click.option("--hosting", type=HOSTING, required=True, help="What it runs on.")
@click.option("--hosting-region", default="", help="The provider's own name for the region, if any.")
@click.option("--description", default="")
@click.option("--multi-az", is_flag=True, help="The cluster offers Multi-AZ (three members).")
@click.option("--endpoint", default=None, help="https://host:8443, when the token's addresses can't be reached.")
@click.pass_context
def create_location(ctx, location, trust_token, metro, hosting, hosting_region, description, multi_az, endpoint):
    """Add an Incus server or cluster as a location, with a trust token (administrators)."""
    body = dict(location=location, trust_token=trust_token, metro=metro, hosting=hosting, hosting_region=hosting_region,
                description=description, multi_az=multi_az)
    if endpoint:
        body["endpoint"] = endpoint
    emit(ctx, "location", client(ctx).create_location(**body))


@main.command("modify-location")
@click.option("--location", required=True)
@click.option("--metro", default=None)
@click.option("--hosting", type=HOSTING, default=None)
@click.option("--hosting-region", default=None)
@click.option("--description", default=None)
@click.option("--multi-az/--no-multi-az", default=None)
@click.pass_context
def modify_location(ctx, location, **changes):
    """Change a console location (administrators); the file's are changed in openrds.yaml."""
    emit(ctx, "location", client(ctx).modify_location(location, **{k: v for k, v in changes.items() if v is not None}))


@main.command("delete-location")
@click.option("--location", required=True)
@click.pass_context
def delete_location(ctx, location):
    """Delete a location with nothing in it (administrators); one with things in it is detached instead."""
    emit(ctx, "location", client(ctx).delete_location(location))


@main.command("detach-location")
@click.option("--location", required=True)
@click.pass_context
def detach_location(ctx, location):
    """Let go of a location and leave everything running in it; prints what is there, to run by hand (administrators)."""
    emit(ctx, "location", client(ctx).detach_location(location))


@main.command("describe-location-inventory")
@click.option("--location", required=True)
@click.pass_context
def describe_location_inventory(ctx, location):
    """What a location holds: each database and machine, its instance names, endpoint and port (administrators)."""
    emit(ctx, "inventory", client(ctx).describe_location_inventory(location))


@main.command("describe-cloud-accounts")
@click.pass_context
def describe_cloud_accounts(ctx):
    """The cloud accounts, without their keys (administrators)."""
    emit(ctx, "cloud_accounts", client(ctx).describe_cloud_accounts())


@main.command("create-cloud-account")
@click.option("--name", required=True, help="Lowercase letters, digits and '-'.")
@click.option("--provider", type=click.Choice(["aws", "hetzner"]), required=True)
@click.option("--access-key", prompt=True, help="The cloud's access key id.")
@click.option("--secret-key", prompt=True, hide_input=True,
              help="Its secret; `-` reads it from standard input. It is checked, sealed and never shown again.")
@click.option("--region", "regions", multiple=True, help="A region it may be used in (default us-east-1).")
@click.pass_context
def create_cloud_account(ctx, name, provider, access_key, secret_key, regions):
    """Add a cloud account (administrators)."""
    if secret_key == "-":
        secret_key = sys.stdin.readline().rstrip("\n")
    body = dict(name=name, provider=provider, access_key=access_key, secret_key=secret_key)
    if regions:
        body["regions"] = list(regions)
    emit(ctx, "cloud_account", client(ctx).create_cloud_account(**body))


@main.command("check-cloud-account")
@click.option("--name", required=True)
@click.pass_context
def check_cloud_account(ctx, name):
    """Check that an account's keys still work (administrators)."""
    emit(ctx, "check", client(ctx).check_cloud_account(name))


@main.command("delete-cloud-account")
@click.option("--name", required=True)
@click.pass_context
def delete_cloud_account(ctx, name):
    """Remove a cloud account that has no hosts (administrators)."""
    emit(ctx, "cloud_account", client(ctx).delete_cloud_account(name))


@main.command("describe-cloud-options")
@click.option("--account", required=True)
@click.option("--region", required=True)
@click.pass_context
def describe_cloud_options(ctx, account, region):
    """The sizes of an account in a region with their hourly price, and the image (administrators)."""
    emit(ctx, "options", client(ctx).describe_cloud_options(account, region))


@main.command("describe-cloud-hosts")
@click.pass_context
def describe_cloud_hosts(ctx):
    """The cloud hosts; machines tagged for OpenRDS that it has no record of are named after them (administrators)."""
    got = client(ctx).describe_cloud_hosts()
    emit(ctx, "cloud_hosts", got["cloud_hosts"])
    if got.get("orphans") and ctx.obj["output"] != "json":
        click.echo("\nAt the cloud, tagged for OpenRDS but with no record here:", err=True)
        for o in got["orphans"]:
            click.echo(f"  {o['account']} {o['region']} {o['id']} {o['name']}", err=True)


@main.command("describe-cloud-host")
@click.option("--host", required=True, help="Its id (see describe-cloud-hosts).")
@click.pass_context
def describe_cloud_host(ctx, host):
    """One cloud host: its state, and why it failed if it did (administrators)."""
    emit(ctx, "cloud_host", client(ctx).describe_cloud_host(host))


@main.command("create-cloud-hosts")
@click.option("--account", required=True)
@click.option("--region", required=True)
@click.option("--size", required=True, help="See describe-cloud-options.")
@click.option("--name", required=True, help="The location's name; hosts are NAME-1 (to NAME-3).")
@click.option("--count", type=click.Choice(["1", "3"]), default="1", help="3 make a Multi-AZ cluster, one per zone.")
@click.option("--metro", default=None, help="Default: the region's.")
@click.option("--description", default="")
@click.option("--yes", is_flag=True, help="Don't ask: the price is shown first, and billing starts at once.")
@click.pass_context
def create_cloud_hosts(ctx, account, region, size, name, count, metro, description, yes):
    """Make one cloud host, or three that form a Multi-AZ cluster, and enrol them as a location (administrators)."""
    c = client(ctx)
    chosen = next((s for s in c.describe_cloud_options(account, region)["sizes"] if s["name"] == size), None)
    if chosen and chosen["hourly"] is not None and (not yes or ctx.obj["output"] != "json"):
        total = chosen["hourly"] * int(count)
        click.echo(f"{count} x {size} at {account} in {region}: ${total:.4f} per hour"
                   + (" (an estimate)" if chosen["price_estimated"] else "") + f", about ${total * 730:.2f} a month.",
                   err=True)
    if not yes:
        click.confirm("Create them and start paying for them?", abort=True)
    body = dict(account=account, region=region, size=size, name=name, count=int(count), description=description)
    if metro:
        body["metro"] = metro
    got = c.create_cloud_hosts(**body)
    emit(ctx, "cloud_hosts", got["hosts"])


@main.command("retry-cloud-host")
@click.option("--host", required=True, help="Its id (see describe-cloud-hosts).")
@click.pass_context
def retry_cloud_host(ctx, host):
    """Try a failed host's set-up again (administrators)."""
    emit(ctx, "cloud_host", client(ctx).retry_cloud_host(host))


@main.command("delete-cloud-host")
@click.option("--host", required=True, help="Its id (see describe-cloud-hosts).")
@click.option("--confirm", default="", help="Its name, or its cluster's: the host, and what was made for it, is "
                                            "destroyed and cannot be got back.")
@click.pass_context
def delete_cloud_host(ctx, host, confirm):
    """Destroy a cloud host (a cluster's three together) and everything made for it (administrators)."""
    emit(ctx, "cloud_host", client(ctx).delete_cloud_host(host, confirm))


@main.command("describe-metros")
@click.pass_context
def describe_metros(ctx):
    """Every metro (an IATA code: NYC, LON), where it is, and the locations placed in it."""
    emit(ctx, "metros", client(ctx).describe_metros())


@main.command("create-metro")
@click.option("--metro", required=True, help="IATA code; a city with several airports takes its metro code (NYC, LON).")
@click.option("--name", required=True)
@click.option("--country", required=True, help="ISO 3166-1 code, e.g. US.")
@click.option("--latitude", type=float, required=True, help="The airport's.")
@click.option("--longitude", type=float, required=True, help="The airport's.")
@click.pass_context
def create_metro(ctx, metro, name, country, latitude, longitude):
    """Add a metro (administrators)."""
    emit(ctx, "metro", client(ctx).create_metro(metro=metro, name=name, country=country, latitude=latitude,
                                                longitude=longitude))


@main.command("delete-metro")
@click.option("--metro", required=True)
@click.pass_context
def delete_metro(ctx, metro):
    """Remove a metro that no location names (administrators)."""
    emit(ctx, "metro", client(ctx).delete_metro(metro))


@main.command("describe-db-engine-versions")
@click.option("--location")
@click.pass_context
def describe_engine_versions(ctx, location):
    emit(ctx, "db_engine_versions", client(ctx).describe_db_engine_versions(location))


@main.command("describe-db-extensions")
@click.option("--engine-version", required=True, help="A PostgreSQL major, such as 19.")
@click.pass_context
def describe_db_extensions(ctx, engine_version):
    """The extensions a PostgreSQL version offers, and the libraries to preload (shared_preload_libraries in a
    parameter group) for the ones that need it."""
    emit(ctx, "db_extensions", client(ctx).describe_db_extensions(engine_version))


@main.command("describe-orderable-db-instance-options")
@location_opt
@click.option("--engine", type=click.Choice(["postgres", "oracle", "mariadb", "sqlserver"]), default="postgres",
              show_default=True)
@click.pass_context
def describe_orderable(ctx, location, engine):
    emit(ctx, "orderable_db_instance_options",
         client(ctx).describe_orderable_db_instance_options(_location_or_default(ctx, location), engine))


@main.command("warm-images")
@location_opt
@click.option("--engine", "engines", multiple=True, type=click.Choice(["postgres", "oracle", "mariadb", "sqlserver"]),
              help="Only this engine's image (repeat for more). Default: every engine's.")
@click.option("--wait", is_flag=True, help="Print the warm-up as it runs, until it has ended.")
@click.pass_context
def warm_images(ctx, location, engines, wait):
    """Cache a location's engine images now, so a first create there doesn't wait for a pull (administrators). It
    also runs on its own when a location is added and when the server starts."""
    c, name = client(ctx), _location_or_default(ctx, location)
    after = c.describe_image_warm_log(name)["next_offset"] if wait else 0
    op = c.warm_images(name, list(engines))
    if not wait:
        emit(ctx, "operation", op)
        return
    while True:
        got = c.describe_image_warm_log(name, after)
        click.echo(got["text"], nl=False)
        after = got["next_offset"]
        if got["done"]:
            break
        time.sleep(2)
    final = c.get_operation(op["operation_id"])
    if final["state"] == "failed":
        raise click.ClickException(f"warm-up failed: {final.get('error') or 'see the log above'}")


@main.command("describe-events")
@team_opt
@click.option("--source-type", type=click.Choice(["db-instance", "db-snapshot", "db-parameter-group",
                                                 "system-container", "system-container-snapshot",
                                                 "pgadmin"]))   # pgadmin: past events
@click.option("--source-identifier")
@click.option("--max-records", type=int, default=100)
@click.pass_context
def describe_events(ctx, source_type, source_identifier, max_records):
    emit(ctx, "events", client(ctx).describe_events(source_type, source_identifier, max_records))


@main.command("describe-db-instance-metrics")
@ident_opt
@click.option("--period", type=click.Choice(["15m", "1h", "3h"]), default="15m", show_default=True)
@click.pass_context
def describe_db_instance_metrics(ctx, ident, period):
    """CPU, memory, storage, connections, TPS and more, sampled every 5 s for the last 3 hours."""
    emit(ctx, "metrics", client(ctx).describe_db_instance_metrics(ident, period))


@main.command("describe-operation")
@click.option("--operation-id", required=True)
@click.pass_context
def describe_operation(ctx, operation_id):
    emit(ctx, "operation", client(ctx).get_operation(operation_id))


@main.command("describe-operations")
@team_opt
@click.option("--resource", help="One resource's operations.")
@click.option("--state", "states", multiple=True, help="pending, running, succeeded or failed; repeat for more "
              "than one. With it, in the order workers take them; without, newest first.")
@click.option("--max-records", type=int, default=100, show_default=True)
@click.pass_context
def describe_operations(ctx, resource, states, max_records):
    """The jobs behind every change (create, modify, back up, ...): what each is for, its state and its error."""
    emit(ctx, "operations", client(ctx).list_operations(resource, list(states), max_records))


RTYPES = {"db": "db-instances", "snapshot": "db-snapshots", "pg": "db-parameter-groups",
          "sc": "system-containers", "scsnap": "system-container-snapshots",
          }


def _split_arn(arn: str) -> tuple[str, str]:
    # ords:<location>:<type>:<id>, the type one of RTYPES' keys
    parts = arn.split(":")
    if len(parts) < 4 or parts[0] != "ords" or parts[2] not in RTYPES:
        raise click.BadParameter(f"not an openrds ARN: {arn}")
    return RTYPES[parts[2]], ":".join(parts[3:])


@main.command("list-tags-for-resource")
@click.option("--resource-name", required=True, help="ARN, e.g. ords:incus-lab:db:orders")
@click.pass_context
def list_tags(ctx, resource_name):
    emit(ctx, "tags", client(ctx).list_tags(*_split_arn(resource_name)))


@main.command("add-tags-to-resource")
@click.option("--resource-name", required=True)
@click.option("--tags", multiple=True, required=True)
@click.pass_context
def add_tags(ctx, resource_name, tags):
    emit(ctx, "tags", client(ctx).add_tags(*_split_arn(resource_name), tags_opt(tags)))


@main.command("remove-tags-from-resource")
@click.option("--resource-name", required=True)
@click.option("--tag-keys", multiple=True, required=True)
@click.pass_context
def remove_tags(ctx, resource_name, tag_keys):
    emit(ctx, "tags", client(ctx).remove_tags(*_split_arn(resource_name), list(tag_keys)))


# --------------------------------------------------------------------------
# waiters
# --------------------------------------------------------------------------
@main.group("wait")
def wait():
    """Block until a resource reaches a state."""


def _waiter(name: str, fetch, ok_status: Optional[str], gone_ok: bool, fail=("failed", "incompatible-parameters")):
    @wait.command(name)
    @click.option("--db-instance-identifier", "ident")
    @click.option("--db-snapshot-identifier", "sid")
    @click.option("--delay", type=float, default=15, show_default=True)
    @click.option("--max-attempts", type=int, default=240, show_default=True)
    @click.pass_context
    def _cmd(ctx, ident, sid, delay, max_attempts):
        target = ident or sid
        if not target:
            raise click.UsageError("an identifier is required")
        c = client(ctx)

        def check():
            try:
                res = fetch(c, target)
            except OpenRDSClientError as e:
                if gone_ok and e.status == 404:
                    return True, None
                raise
            if res["status"] in fail:
                raise OpenRDSClientError(0, "WaiterFailure",
                                         f"{target} entered {res['status']}: {res.get('status_reason') or ''}")
            return (ok_status is not None and res["status"] == ok_status), res
        c.wait(check, delay, max_attempts)
    return _cmd


_waiter("db-instance-available", lambda c, i: c.describe_db_instances(i)[0], "available", False)
_waiter("db-instance-stopped", lambda c, i: c.describe_db_instances(i)[0], "stopped", False)
_waiter("db-instance-deleted", lambda c, i: c.describe_db_instances(i)[0], None, True)
_waiter("db-snapshot-available", lambda c, s: c.describe_db_snapshots(s)[0], "available", False)
_waiter("db-snapshot-deleted", lambda c, s: c.describe_db_snapshots(s)[0], None, True)


def _sc_waiter(name: str, opt: str, fetch, ok_status: Optional[str], gone_ok: bool):
    """A waiter for a machine or its snapshot (one identifier option each)."""
    @wait.command(name)
    @click.option(opt, "target", required=True)
    @click.option("--delay", type=float, default=5, show_default=True)
    @click.option("--max-attempts", type=int, default=240, show_default=True)
    @click.pass_context
    def _cmd(ctx, target, delay, max_attempts):
        c = client(ctx)

        def check():
            try:
                res = fetch(c, target)
            except OpenRDSClientError as e:
                if gone_ok and e.status == 404:
                    return True, None
                raise
            if res["status"] == "failed":
                raise OpenRDSClientError(0, "WaiterFailure",
                                         f"{target} entered failed: {res.get('status_reason') or ''}")
            return (ok_status is not None and res["status"] == ok_status), res
        c.wait(check, delay, max_attempts)
    return _cmd


_SC, _SCSNAP = "--system-container-identifier", "--system-container-snapshot-identifier"
_sc_waiter("backup-available", "--backup-identifier", lambda c, b: c.describe_backups(b)[0], "available", False)
_sc_waiter("backup-deleted", "--backup-identifier", lambda c, b: c.describe_backups(b)[0], None, True)
_sc_waiter("bucket-available", "--bucket-name", lambda c, b: c.describe_buckets(b)[0], "available", False)
_sc_waiter("bucket-deleted", "--bucket-name", lambda c, b: c.describe_buckets(b)[0], None, True)
_sc_waiter("system-container-available", _SC, lambda c, i: c.describe_system_containers(i)[0], "available", False)
_sc_waiter("system-container-stopped", _SC, lambda c, i: c.describe_system_containers(i)[0], "stopped", False)
_sc_waiter("system-container-deleted", _SC, lambda c, i: c.describe_system_containers(i)[0], None, True)
_sc_waiter("system-container-snapshot-available", _SCSNAP,
           lambda c, s: c.describe_system_container_snapshots(s)[0], "available", False)
_sc_waiter("system-container-snapshot-deleted", _SCSNAP,
           lambda c, s: c.describe_system_container_snapshots(s)[0], None, True)


if __name__ == "__main__":  # pragma: no cover
    main()
