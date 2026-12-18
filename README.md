<p align="center"><img src="docs/openrds-top.png" width="564" alt="OpenRDS"></p>

<p align="center"><b>Managed databases on your own servers, from your terminal.</b></p>

<p align="center">
<a href="#install">Install</a>&nbsp;&nbsp;•&nbsp;&nbsp;<a href="#sign-in">Sign in</a>&nbsp;&nbsp;•&nbsp;&nbsp;<a href="#databases">Databases</a>&nbsp;&nbsp;•&nbsp;&nbsp;<a href="#machines">Machines</a>&nbsp;&nbsp;•&nbsp;&nbsp;<a href="#object-storage">Object Storage</a>&nbsp;&nbsp;•&nbsp;&nbsp;<a href="#the-python-client">Python</a>
</p>

`openrds` is the command line for OpenRDS. Everything the [web console](https://github.com/openrds-io/console)
does, you can do here, or in a script.

```bash
pip install git+https://github.com/openrds-io/cli
export OPENRDS_ENDPOINT=https://openrds.example.com      # your OpenRDS server
openrds login
openrds create-db-instance --db-instance-identifier orders --location localhost
openrds wait db-instance-available --db-instance-identifier orders
openrds open-db-instance-console --db-instance-identifier orders
```

|                    |                                                                                     |
|--------------------|-------------------------------------------------------------------------------------|
| **Databases**      | PostgreSQL, MariaDB, Oracle and SQL Server. Replicas, snapshots, backups, point-in-time restore. |
| **Machines**       | Linux machines you SSH into, or open a shell on from your terminal.                 |
| **Object Storage** | S3-compatible buckets, with access keys of their own.                               |

## Contents

1. [Install](#install)
2. [Sign in](#sign-in)
3. [Output and errors](#output-and-errors)
4. [Databases](#databases)
5. [Snapshots, backups and restores](#snapshots-backups-and-restores)
6. [Machines](#machines)
7. [Object Storage](#object-storage)
8. [Activity and tags](#activity-and-tags)
9. [Users](#users)
10. [Teams](#teams)
11. [The Python client](#the-python-client)
12. [Other commands](#other-commands)

## Install

You need Python 3.11 or newer, and an OpenRDS server to talk to.

```bash
pip install git+https://github.com/openrds-io/cli
openrds --version
```

`openrds --help` lists every command, and `openrds <command> --help` shows its options.

## Sign in

Tell `openrds` where your server is, then sign in:

```bash
export OPENRDS_ENDPOINT=https://openrds.example.com
openrds login
```

`openrds login` shows a code and opens the console in your browser. Sign in there as you usually do, check that the
code matches, and approve. The command line then gets a token of its own that lasts 30 days, kept in the macOS
Keychain or in `~/.config/openrds/credentials`. It never sees your password. On a machine without a browser, use
`openrds login --no-browser` and open the link it shows somewhere else.

| Command        | What it does                                                    |
|----------------|-----------------------------------------------------------------|
| `login`        | Sign in through the console                                     |
| `logout`       | Revoke the token `login` kept, and forget it                    |
| `whoami`       | Who you're signed in as                                         |
| `create-token` | A personal token for scripts, shown once (`--days`, up to 365)  |
| `describe-tokens` | Your personal tokens: made, last used, expires               |
| `delete-token` | Revoke one of your tokens                                       |
| `describe-version` | The server's version and this command's                     |

**Scripts and CI** use a personal token instead of `login`. Make one with `create-token` or on My account in the
console, and give it to the script:

```bash
export OPENRDS_TOKEN=...
```

If your server still has the self-signed certificate it was installed with, point `REQUESTS_CA_BUNDLE` at a copy of
it (`/etc/openrds/tls/server.crt` on the server).

## Output and errors

Every command prints JSON by default. `-o table` is for reading, and `-o text` (tab-separated) is for scripts. Set
`OPENRDS_OUTPUT` to change the default.

```bash
openrds -o table describe-db-instances
```

When the server refuses a command, `openrds` prints its error with a code, such as `RDS-2002`, and exits with 254.
When it can't reach the server, it exits with 255.

Commands that take a while come with a matching `wait`, which returns once the resource is ready:

```bash
openrds wait db-instance-available --db-instance-identifier orders
```

## Databases

A database instance is one PostgreSQL, MariaDB, Oracle or SQL Server server. You choose its engine, size and storage; OpenRDS
runs it.

```bash
openrds create-db-instance --db-instance-identifier orders --location localhost \
    --db-instance-class db.medium --allocated-storage 50 \
    --db-name orders --daily-backup                       # asks for the master password
openrds wait db-instance-available --db-instance-identifier orders
openrds -o table describe-db-instances
```

PostgreSQL is the default engine. `--engine mariadb` makes a MariaDB 11.8 database, and `--engine oracle
--accept-license` an Oracle 26ai Free one, and `--engine sqlserver --accept-license` a SQL Server
2025 Standard one; `--accept-license` confirms you accept Oracle's Free Use Terms, or hold a SQL Server license. `describe-locations` lists where databases can go, and
`describe-orderable-db-instance-options --location localhost` the sizes on offer there.

**Connect from your terminal.** `open-db-instance-console` opens psql (PostgreSQL), mariadb (MariaDB), SQL*Plus (Oracle) or sqlcmd (SQL Server) on the
database, through the server: no password, client or open port needed.

```bash
openrds open-db-instance-console --db-instance-identifier orders
openrds tail-db-log-file --db-instance-identifier orders            # follow the PostgreSQL log
```

**Change a database.** Most changes apply at once; some wait for a reboot.

```bash
openrds modify-db-instance --db-instance-identifier orders --db-instance-class db.large
openrds create-db-instance-read-replica --db-instance-identifier orders-ro \
    --source-db-instance-identifier orders
```

**Parameter groups** hold a database's settings, such as `max_connections`. Make one, change it, and give it to
databases:

```bash
openrds create-db-parameter-group --db-parameter-group-name oltp --db-parameter-group-family postgres19
openrds modify-db-parameter-group --db-parameter-group-name oltp --parameters max_connections=400
openrds modify-db-instance --db-instance-identifier orders --db-parameter-group-name oltp
openrds reboot-db-instance --db-instance-identifier orders
```

| Command | What it does |
|---|---|
| `create-db-instance` | A new database |
| `describe-db-instances` | Your databases, or one of them |
| `modify-db-instance` | Change size, storage, password, parameter group, daily backups |
| `start-db-instance`, `stop-db-instance`, `reboot-db-instance` | Start, stop or reboot it |
| `delete-db-instance` | Delete it: name a final snapshot with `--final-db-snapshot-identifier`, or `--skip-final-snapshot` |
| `create-db-instance-read-replica` | A read-only copy that follows the database (PostgreSQL) |
| `promote-read-replica` | Turn a replica into a database of its own |
| `failover-db-instance` | Fail a Multi-AZ database over to a standby, in `--target-availability-zone` or one the service picks |
| `open-db-instance-console` | psql or SQL*Plus in this terminal |
| `describe-db-instance-metrics` | CPU, memory, storage, connections and more, for the last 15 minutes to 3 hours |
| `describe-db-log-files` | A PostgreSQL database's log files |
| `tail-db-log-file` | Follow its log as it's written |
| `download-db-log-file-portion` | Print part of a log file |
| `create-db-parameter-group`, `describe-db-parameter-groups`, `delete-db-parameter-group` | Parameter groups |
| `describe-db-parameters` | A parameter group's settings |
| `modify-db-parameter-group`, `reset-db-parameter-group` | Change settings, or put them back |
| `describe-db-engines`, `describe-db-engine-versions` | The engines and versions on offer |
| `describe-orderable-db-instance-options` | The sizes a location offers |
| `describe-locations` | Where things can be made (`--health` checks each one) |
| `describe-events` | Recent events for a database, snapshot or machine |

## Snapshots, backups and restores

A **snapshot** is a copy of a whole database, kept on the server. A **backup** is a PostgreSQL dump kept in Object
Storage. Daily backups are turned on with `--daily-backup` on `create-db-instance` or `modify-db-instance`. A
restore always makes a new database, and leaves the old one as it is.

```bash
openrds create-db-snapshot --db-snapshot-identifier orders-before-upgrade --db-instance-identifier orders
openrds restore-db-instance-from-db-snapshot --db-instance-identifier orders-copy \
    --db-snapshot-identifier orders-before-upgrade

openrds restore-db-instance-to-point-in-time --source-db-instance-identifier orders \
    --target-db-instance-identifier orders-at-nine --restore-time 2026-12-03T09:00:00Z

openrds create-backup --db-instance-identifier orders
openrds describe-backups --db-instance-identifier orders
```

| Command | What it does |
|---|---|
| `create-db-snapshot`, `describe-db-snapshots`, `delete-db-snapshot` | Snapshots |
| `restore-db-instance-from-db-snapshot` | A new database from a snapshot |
| `restore-db-instance-to-point-in-time` | A new database as it was at a given time, or at the latest time possible (PostgreSQL) |
| `create-backup`, `describe-backups`, `delete-backup` | Backups into Object Storage (PostgreSQL) |
| `restore-db-instance-from-backup` | A new database from a backup |

## Machines

A machine is a Linux system you use like a small server: Debian or Ubuntu, with your SSH key and `sudo`.

```bash
openrds create-system-container --system-container-identifier web1 --location localhost \
    --image ubuntu/24.04 --ssh-public-key-file ~/.ssh/id_ed25519.pub
openrds wait system-container-available --system-container-identifier web1
openrds open-system-container-console --system-container-identifier web1     # a shell, no SSH needed
```

`describe-system-containers` shows each machine's address (`endpoint`) and login user.
`describe-orderable-container-options --location localhost` lists the images and sizes.

| Command | What it does |
|---|---|
| `create-system-container` | A new machine |
| `describe-system-containers` | Your machines, or one of them |
| `modify-system-container` | Change its size (while it runs) or grow its storage |
| `start-system-container`, `stop-system-container`, `reboot-system-container` | Start, stop or reboot it |
| `delete-system-container` | Delete it (`--final-snapshot-identifier` keeps a snapshot) |
| `open-system-container-console` | A shell on it, in this terminal |
| `describe-system-container-metrics` | CPU, memory, storage and network |
| `create-system-container-snapshot`, `describe-system-container-snapshots`, `delete-system-container-snapshot` | Snapshots, which outlive their machine |
| `restore-system-container-from-snapshot` | A new machine from a snapshot |
| `describe-orderable-container-options` | The images and sizes a location offers |
| `create-ssh-key` | A new key pair; the private key is shown once, or saved with `--private-key-file` |
| `import-ssh-key` | Keep one of your own public keys |
| `describe-ssh-keys`, `modify-ssh-key`, `delete-ssh-key` | Your SSH keys |

## Object Storage

Buckets work with any S3 tool. Give each tool an access key of its own.

```bash
openrds create-bucket --bucket-name logs
openrds create-bucket-key --bucket-name logs --key-name shipper --role read-write   # the secret is shown once
openrds -o table describe-bucket-objects --bucket-name logs --prefix 2026/
```

| Command | What it does |
|---|---|
| `create-bucket`, `describe-buckets`, `delete-bucket` | Buckets (a bucket must be empty to delete it) |
| `describe-bucket-usage` | How much a bucket holds |
| `create-bucket-key`, `describe-bucket-keys`, `delete-bucket-key` | Access keys, read-only or read-write |
| `describe-bucket-objects` | A bucket's folders and files, one folder at a time |
| `delete-bucket-object` | Delete a file |

Uploading and downloading files is for your S3 tools, or the console.

## Activity and tags

Every change made through the console, the command line or a script is recorded, with who made it.

```bash
openrds -o table describe-activity --kind cluster --failed
openrds add-tags-to-resource --resource-name ords:localhost:db:orders --tags team=core
```

| Command | What it does |
|---|---|
| `describe-activity` | What was changed, and by whom, newest first |
| `describe-action-log` | Sign-ins and changes, and why any failed (administrators see everyone's) |
| `add-tags-to-resource`, `list-tags-for-resource`, `remove-tags-from-resource` | Tags, as `key=value` |

## Users

People sign in to the console and the command line as OpenRDS users. Administrators manage them:

```bash
openrds add-user maria --email maria@example.com --no-password    # they set their own password, or use Google
openrds -o table describe-users
```

| Command | What it does |
|---|---|
| `add-user`, `describe-users`, `delete-user` | Users |
| `modify-user` | Change a user's role or email, or turn their sign-in off |
| `set-password` | Change a user's password |
| `unlock-user` | Let a user locked out by wrong passwords sign in again |
| `remove-second-step` | Reset a user's authenticator app or text messages |
| `new-recovery-codes` | New recovery codes for yourself |
| `describe-sign-in-attempts` | Who tried to sign in, and how it went |

## Teams

Everything you make belongs to a team, and you see only what your teams own. Every user has a team of their own;
administrators make shared teams and put people in them (openrds-api's README, "Teams", has the rules).

`--team` says which team: a create goes in it, and a list shows only its. Without it a create goes in your own team
(`default` for a config token with no user) and a list shows all your teams. A list about one resource (its snapshots,
backups, events or activity) and a fetch of one resource by name show it whatever its team. `OPENRDS_TEAM` sets it for every command that takes it.

```bash
openrds create-db-instance --db-instance-identifier orders --location localhost --team ops ...
OPENRDS_TEAM=ops openrds -o table describe-db-instances
```

## A default location

`--location` can be left out. A command that needs a location takes the first of these that is set:

1. `--location NAME`
2. `OPENRDS_LOCATION=NAME`
3. `location = "NAME"` in `~/.config/openrds/config` (TOML; `$XDG_CONFIG_HOME/openrds/config` when that is set)
4. the server's own `default_location` (in openrds-api's config; `openrds describe-locations` shows it as `default`)

```bash
echo 'location = "metro1"' >> ~/.config/openrds/config
openrds create-db-instance --db-instance-identifier orders ...        # goes to metro1
```

With none of the four, a create is refused and says which locations there are.

## Metros

A location can say where it is: a metro, an IATA code (`NYC`, `LON`, `CMH`; a city with several airports takes its
metro code). `describe-locations` then shows the metro, its country, flag and global region; `describe-metros` lists
every metro and the locations placed in it. Administrators add and remove metros:

```bash
openrds describe-metros
openrds create-metro --metro YOW --name Ottawa --country CA --latitude 45.3225 --longitude -75.6692
openrds delete-metro --metro YOW
```

## Locations

Administrators add Incus servers and clusters as locations without editing `openrds.yaml`. On the Incus server make a
trust token, then give it to OpenRDS; OpenRDS makes its own key, has Incus trust it, and finds the cluster's hosts:

```bash
incus config trust add openrds-lab-nyc                       # on the Incus server: prints the token
openrds create-location --location lab-nyc --trust-token <token> --metro NYC --hosting PRIVATE
openrds describe-location --location lab-nyc                 # its hosts and what is in it
openrds modify-location --location lab-nyc --description "Lab, New York"
openrds delete-location --location lab-nyc                   # only when nothing is in it
```

A location with things in it can be **detached**: OpenRDS lets go of it, and every database and machine keeps running
where it is, to be run by hand. `describe-location-inventory` lists them, with their instance names, endpoints and ports.
Locations in `openrds.yaml` are shown too, but can only be changed there (deleting one detaches it).

**Engine images.** A location caches each engine's image (MariaDB's and Oracle's are pulled from their registries)
when it is added and whenever the server starts, so the first create there doesn't wait for a pull.
`describe-orderable-db-instance-options` shows each engine's `image_state` (`ready`, `preparing` or `not_cached`), and
`warm-images` caches them now:

```bash
openrds warm-images --location lab-nyc --wait               # every engine's; --engine oracle for one
```

```bash
openrds detach-location --location lab-nyc
openrds describe-location-inventory --location lab-nyc
```

Snapshots, backups, read replicas, restores and bucket keys go in their source's team, so the commands that make them
take no `--team`. Tables show each resource's team, and `whoami` shows yours.

| Command | What it does |
|---|---|
| `describe-teams` | Your teams and who is in each (every team, for an administrator) |
| `create-team`, `delete-team` | Make a shared team, or delete one that owns nothing (administrators) |
| `add-team-member`, `remove-team-member` | Put a user in a team, or take them out (administrators) |


## Cloud hosts

Administrators can have OpenRDS make the servers too: add a cloud account, see what a host costs, and create one
host, or three that form a Multi-AZ cluster. Each becomes a location with no token to paste. Only AWS is offered so
far. The secret key is checked, sealed on the server and never shown again; `--secret-key -` reads it from standard
input, and it is asked for if left out.

```bash
openrds create-cloud-account --name aws-lab --provider aws --access-key AKIA... --secret-key -
openrds describe-cloud-options --account aws-lab --region us-east-1      # sizes with their hourly price
openrds create-cloud-hosts --account aws-lab --region us-east-1 --size t3.small --name lab-aws --count 1
openrds describe-cloud-hosts                                              # creating, setting-up, ready, failed
openrds delete-cloud-host --host <id> --confirm lab-aws-1                 # the name back; a cluster's by its own name
```

`create-cloud-hosts` shows the price per hour first and asks before it creates anything (`--yes` skips the question,
not the price). A failed host keeps what exists so it can be tried again (`retry-cloud-host`) or destroyed;
`describe-cloud-hosts` also names machines at the cloud that are tagged for OpenRDS but have no record. Destroying a
host is refused while its location holds databases or machines.

## The Python client

The package also has the Python client the command is built on, with one method per command:

```python
from openrds_cli.client import OpenRDSClient, OpenRDSClientError

c = OpenRDSClient("https://openrds.example.com", token="...")
try:
    for db in c.describe_db_instances():
        print(db["db_instance_identifier"], db["status"])
except OpenRDSClientError as e:      # e.message_code is the error's code, such as "RDS-2002"
    print(e)
```

## Other commands

<details>
<summary>For whoever runs the server</summary>

| Command | What it does |
|---|---|
| `describe-operations`, `describe-operation` | The jobs behind each change, and their errors |
| `describe-worker` | The server's job worker and what it is doing |
| `describe-lan-pool-workstations`, `modify-lan-pool-workstation`, `reset-lan-pool-workstation` | Backup retention for workstations on the LAN pool |

</details>

<details>
<summary>Everything <code>wait</code> can wait for</summary>

`openrds wait` followed by: `db-instance-available`, `db-instance-stopped`, `db-instance-deleted`,
`db-snapshot-available`, `db-snapshot-deleted`, `backup-available`, `backup-deleted`, `system-container-available`,
`system-container-stopped`, `system-container-deleted`, `system-container-snapshot-available`,
`system-container-snapshot-deleted`.

</details>

## License

[Business Source License 1.1](LICENSE.md): you may use OpenRDS in production, but not to offer it to others as a
hosted service. Each version becomes AGPL-3.0 four years after its release, and all of them by December 31, 2029.
Contributing: [CONTRIBUTING.md](CONTRIBUTING.md).
