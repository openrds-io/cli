"""Python client for the openrds REST API: one method per API call. The `openrds` command and the web console
both go through it."""
from __future__ import annotations

import time
from typing import Any, Optional
from urllib.parse import quote

import requests


class OpenRDSClientError(Exception):
    def __init__(self, status: int, code: str, message: str, details: Optional[dict] = None,
                 message_code: Optional[str] = None, args: Optional[dict] = None):
        super().__init__(f"{code}: {message}")
        self.status, self.code, self.message, self.details = status, code, message, details or {}
        self.message_code, self.values = message_code, args or {}   # messages.py's code and its values

    @classmethod
    def of(cls, status: int, err: dict, fallback: str) -> "OpenRDSClientError":
        """The error in an API response's {"error": ...} body."""
        return cls(status, err.get("code", "Error"), err.get("message", fallback), err.get("details"),
                   err.get("message_code"), err.get("args"))


# The calls a team goes with: a create's body takes `team`, a list's query `?team=` (openrds-api's README, Teams).
# Things made from a resource (snapshots, backups, replicas, restores, keys) take its team, so their
# creates are not here; nor is a fetch of one resource by its name.
TEAM_CREATES = frozenset({"/v1/db-instances", "/v1/db-parameter-groups", "/v1/secrets/ssh-keys", "/v1/system-containers",
                          "/v1/buckets",
                          "/v1/data-managers",
                          })
TEAM_LISTS = frozenset({"/v1/db-instances", "/v1/db-snapshots", "/v1/db-parameter-groups", "/v1/secrets/ssh-keys",
                        "/v1/system-containers", "/v1/system-container-snapshots", "/v1/backups",
                        "/v1/events", "/v1/operations", "/v1/activity",
                        "/v1/buckets", "/v1/bucket-keys",
                        "/v1/data-managers",
                        })
# A list about one resource (its snapshots, backups, events, operations or activity) is not narrowed by the team
# default: the resource already says which team, and it may be another of the caller's.
ONE_RESOURCE = frozenset({"db_instance_identifier", "system_container_identifier", "source_identifier", "resource",
                          "resource_id"})


class OpenRDSClient:
    def __init__(self, endpoint: str = "http://127.0.0.1:8080", token: Optional[str] = None,
                 timeout: float = 30.0, session: Optional[requests.Session] = None, team: Optional[str] = None):
        """`team`: creates go in it and lists show only its (None: the caller's own team, and all their teams)."""
        self.team = team or None
        self.endpoint = endpoint.rstrip("/")
        self.timeout = timeout
        self.s = session or requests.Session()
        if token:
            self.s.headers["Authorization"] = f"Bearer {token}"

    def _req(self, method: str, path: str, *, params: Optional[dict] = None, json: Any = None) -> dict:
        params = {k: (str(v).lower() if isinstance(v, bool) else v) for k, v in (params or {}).items()
                  if v is not None}
        if self.team and method == "GET" and path in TEAM_LISTS and not ONE_RESOURCE & params.keys():
            params.setdefault("team", self.team)
        if self.team and method == "POST" and path in TEAM_CREATES and isinstance(json, dict):
            json = {"team": self.team, **json}
        try:
            r = self.s.request(method, self.endpoint + path, params=params, json=json, timeout=self.timeout)
        except requests.RequestException as e:
            raise OpenRDSClientError(0, "ConnectionError", f"cannot reach {self.endpoint}: {e}") from e
        try:
            body = r.json()
        except ValueError:
            raise OpenRDSClientError(r.status_code, "InvalidResponse", r.text[:300]) from None
        if r.status_code >= 400:
            err = body.get("error") or {}
            raise OpenRDSClientError.of(r.status_code, err, r.reason)
        return body

    def _raw(self, method: str, path: str, *, data: Optional[bytes] = None,
             content_type: Optional[str] = None) -> tuple[bytes, str]:
        """For object bodies: send or receive bytes instead of JSON. Errors are JSON, as everywhere."""
        headers = {"Content-Type": content_type} if content_type else {}
        try:
            r = self.s.request(method, self.endpoint + path, data=data, headers=headers, timeout=self.timeout)
        except requests.RequestException as e:
            raise OpenRDSClientError(0, "ConnectionError", f"cannot reach {self.endpoint}: {e}") from e
        if r.status_code >= 400:
            try:
                err = (r.json() or {}).get("error") or {}
            except ValueError:
                err = {}
            raise OpenRDSClientError.of(r.status_code, err, r.reason)
        return r.content, r.headers.get("Content-Type", "application/octet-stream")

    def describe_version(self) -> str:
        """The API's version (answered without a token)."""
        return self.describe_server()["version"]

    def describe_server(self) -> dict:
        """The API's version and, when its install set one, console_url: the address users reach it at (no token)."""
        return self._req("GET", "/v1/version")

    def describe_engines(self) -> list[dict]:
        """Each engine's label and fixed facts (Oracle's port, admin user, limits, ...)."""
        return self._req("GET", "/v1/engines")["engines"]

    # users (console logins)
    def create_user(self, name: str, password: Optional[str] = None, role: Optional[str] = None,
                    email: Optional[str] = None) -> dict:
        body = {"user_name": name, "password": password, "role": role, "email": email}
        return self._req("POST", "/v1/users", json={k: v for k, v in body.items() if v is not None})["user"]

    def modify_user(self, name: str, **changes) -> dict:
        """password (with current_password for your own, as an ordinary user), role, email ("" removes), enabled."""
        return self._req("PATCH", f"/v1/users/{name}", json=changes)["user"]

    def unlock_user(self, name: str) -> dict:
        return self._req("POST", f"/v1/users/{name}/unlock")["user"]

    def describe_sign_in_attempts(self, user: Optional[str] = None, ok: Optional[bool] = None, limit: int = 25,
                                  offset: int = 0) -> dict:
        """{"sign_in_attempts": [...newest first], "total": n}"""
        return self._req("GET", "/v1/sign-in-attempts", params={"user": user, "ok": ok, "limit": limit,
                                                                 "offset": offset})

    def describe_users(self, name: Optional[str] = None) -> list[dict]:
        if name:
            return [self._req("GET", f"/v1/users/{name}")["user"]]
        return self._req("GET", "/v1/users")["users"]

    def set_user_password(self, name: str, password: str, current_password: Optional[str] = None) -> dict:
        body = {"password": password, **({"current_password": current_password} if current_password is not None else {})}
        return self._req("PATCH", f"/v1/users/{name}", json=body)["user"]

    def delete_user(self, name: str) -> dict:
        return self._req("DELETE", f"/v1/users/{name}")

    # teams (openrds-api's README, Teams): administrators make them and change who is in them
    def create_team(self, name: str) -> dict:
        return self._req("POST", "/v1/teams", json={"team_name": name})["team"]

    def describe_teams(self, name: Optional[str] = None) -> list[dict]:
        """Every team for an administrator; anyone else the teams they are in."""
        if name:
            return [self._req("GET", f"/v1/teams/{name}")["team"]]
        return self._req("GET", "/v1/teams")["teams"]

    def delete_team(self, name: str) -> dict:
        return self._req("DELETE", f"/v1/teams/{name}")

    def add_team_member(self, name: str, user: str) -> dict:
        return self._req("PUT", f"/v1/teams/{name}/members/{user}")["team"]

    def remove_team_member(self, name: str, user: str) -> dict:
        return self._req("DELETE", f"/v1/teams/{name}/members/{user}")["team"]

    def modify_team(self, name: str, customer_type: Optional[str] = None) -> dict:
        """A superuser's change to a team: its customer type, which picks its price plan."""
        body = {"customer_type": customer_type} if customer_type is not None else {}
        return self._req("PATCH", f"/v1/teams/{name}", json=body)["team"]

    # usage (openrds-api's GET /v1/usage): a team's month priced under its plan and the same on AWS RDS
    def describe_usage(self, team: Optional[str] = None, month: Optional[str] = None,
                       plan: Optional[str] = None) -> dict:
        """`team`'s month (None: the caller's own team; the client's team isn't applied), `month` YYYY-MM (None: this
        month); `plan` another price plan, for superusers."""
        return self._req("GET", "/v1/usage", params={"team": team, "month": month, "plan": plan})["usage"]

    def describe_team_usage(self, month: Optional[str] = None, plan: Optional[str] = None) -> dict:
        """Every team's month in totals, for superusers; each under its own plan, or `plan`."""
        return self._req("GET", "/v1/usage/teams", params={"month": month, "plan": plan})["usage"]

    # sample invoices (openrds-api's GET /v1/invoices): a team's closed months, priced once, and the month so far
    def describe_invoices(self, team: Optional[str] = None, month: Optional[str] = None,
                          all_teams: bool = False) -> dict:
        """`team`'s stored invoices, newest first, with the month in progress as `draft` (None: the caller's own team).
        `all_teams`: every team's, for superusers; `month` narrows to one month."""
        return self._req("GET", "/v1/invoices", params={"team": team, "month": month,
                                                        "all": "1" if all_teams else None})

    def describe_invoice(self, number: str, team: Optional[str] = None) -> dict:
        """One invoice with its document; `number` "draft" is the month in progress, priced now."""
        if number == "draft":
            return self._req("GET", "/v1/invoices/draft", params={"team": team})["invoice"]
        return self._req("GET", f"/v1/invoices/{number}")["invoice"]

    def run_invoice_pass(self, as_of: Optional[str] = None) -> dict:
        """The month-end invoice pass as of `as_of` (now when None): the test clock of a dev or lab install
        (testing: clock: true), for administrators."""
        return self._req("POST", "/v1/invoice-pass", json={"as_of": as_of} if as_of else {})

    # free credits and the card gate
    def describe_billing(self, team: Optional[str] = None) -> dict:
        """`team`'s free credits, this month's spend against the no-card limit, its card, tier and state (None: the
        caller's own team)."""
        return self._req("GET", "/v1/billing", params={"team": team})["billing"]

    def grant_credits(self, team: str, amount: float, days: int = 90) -> dict:
        """Credits for `team`, `amount` dollars for `days` from now: superusers."""
        return self._req("POST", "/v1/billing/grants", json={"team_name": team, "amount": amount, "days": days})["grant"]

    def start_card_check(self, team: Optional[str] = None) -> dict:
        """Begin adding a card to `team`: the provider, its publishable key and the client secret the browser
        confirms the card with. The card is the team's once the provider calls the API back."""
        return self._req("POST", "/v1/billing/card", params={"team": team})["card_check"]

    def remove_card(self, team: Optional[str] = None) -> dict:
        """Take `team`'s card off; it is back to the no-card limits."""
        return self._req("DELETE", "/v1/billing/card", params={"team": team})["billing_card"]

    def add_test_card(self, team: str, last4: str = "4242", brand: str = "visa",
                      fingerprint: Optional[str] = None) -> dict:
        """A card for `team` without a browser: administrators, on an install with the fake payment provider."""
        body = {"team_name": team, "last4": last4, "brand": brand}
        if fingerprint:
            body["fingerprint"] = fingerprint
        return self._req("POST", "/v1/billing/test-card", json=body)["event"]

    def run_billing_pass(self) -> dict:
        """The hourly billing check now (grants, emails, holds): administrators. {team: state}."""
        return self._req("POST", "/v1/billing-pass")["teams"]

    # personal tokens: the caller's own
    def whoami(self) -> dict:
        return self._req("GET", "/v1/whoami")

    def create_token(self, name: str, days: Optional[int] = None) -> dict:
        """A new personal token for the caller; its "token" is shown only here."""
        body = {"token_name": name, **({"days": days} if days else {})}
        return self._req("POST", "/v1/tokens", json=body)["token"]

    def describe_tokens(self) -> list[dict]:
        return self._req("GET", "/v1/tokens")["tokens"]

    def delete_token(self, token_id: str) -> dict:
        return self._req("DELETE", f"/v1/tokens/{token_id}")["token"]

    def google_login(self, id_token: str, client_ip: Optional[str] = None) -> dict:
        """Log in with Google: the ID token from Google's sign-in, checked by openrds-api; recorded like a password.
        {"user"}, or, signing up, {"choose_name" (a token), "email", "suggested"} for complete_sign_up."""
        body = {"id_token": id_token, **({"client_ip": client_ip} if client_ip else {})}
        return self._req("POST", "/v1/auth/google", json=body)

    def sign_in(self, name: str, password: str, client_ip: Optional[str] = None,
                trusted_device: Optional[str] = None) -> dict:
        """The password step, recorded in the action log with `client_ip` (the browser's address): {"user"} when
        that's all it takes, else {"challenge", "two_step"} for the second step."""
        body = {"user_name": name, "password": password, **({"client_ip": client_ip} if client_ip else {}),
                **({"trusted_device": trusted_device} if trusted_device else {})}
        return self._req("POST", "/v1/auth/check", json=body)

    def second_step(self, challenge: str, method: str, code: str, trust_device: bool = False,
                    client_ip: Optional[str] = None) -> dict:
        """The code from an authenticator app (totp), a text (sms) or a recovery code: {"user"}, and with
        trust_device, {"trusted_device", "trusted_until"}."""
        body = {"challenge": challenge, "method": method, "code": code, "trust_device": trust_device,
                **({"client_ip": client_ip} if client_ip else {})}
        return self._req("POST", "/v1/auth/2fa", json=body)

    def send_sign_in_text(self, challenge: str) -> dict:
        return self._req("POST", "/v1/auth/2fa/sms/send", json={"challenge": challenge})

    @staticmethod
    def _step(challenge: Optional[str], **body) -> dict:
        return {**({"challenge": challenge} if challenge else {}), **{k: v for k, v in body.items() if v is not None}}

    def totp_setup(self, challenge: Optional[str] = None) -> dict:
        """A new authenticator secret: {"secret", "secret_grouped", "otpauth_uri"}. During a sign-in, its challenge;
        otherwise for the signed-in user."""
        return self._req("POST", "/v1/auth/2fa/totp/setup", json=self._step(challenge))

    def totp_confirm(self, code: str, challenge: Optional[str] = None, trust_device: bool = False,
                     client_ip: Optional[str] = None) -> dict:
        """{"recovery_codes" (or None)}, and during a sign-in {"user", ...} too."""
        return self._req("POST", "/v1/auth/2fa/totp/confirm",
                         json=self._step(challenge, code=code, trust_device=trust_device, client_ip=client_ip))

    def sms_setup(self, phone: str, challenge: Optional[str] = None) -> dict:
        return self._req("POST", "/v1/auth/2fa/sms/setup", json=self._step(challenge, phone=phone))

    def sms_confirm(self, code: str, challenge: Optional[str] = None, trust_device: bool = False,
                    client_ip: Optional[str] = None) -> dict:
        return self._req("POST", "/v1/auth/2fa/sms/confirm",
                         json=self._step(challenge, code=code, trust_device=trust_device, client_ip=client_ip))

    def new_recovery_codes(self) -> list[str]:
        return self._req("POST", "/v1/auth/2fa/recovery-codes")["recovery_codes"]

    def remove_second_step(self, name: str, method: str) -> dict:
        """method: totp or sms."""
        return self._req("DELETE", f"/v1/users/{name}/2fa/{method}")["user"]

    def email_start(self, email: str) -> dict:
        """Continue with email: {"next": "password" or "create", "sign_up": whether strangers may sign up}."""
        return self._req("POST", "/v1/auth/email/start", json={"email": email})

    def create_password(self, email: str, password: str, user_name: Optional[str] = None,
                        client_ip: Optional[str] = None) -> dict:
        body = {"email": email, "password": password, **({"user_name": user_name} if user_name else {}),
                **({"client_ip": client_ip} if client_ip else {})}
        return self._req("POST", "/v1/auth/password/create", json=body)

    def complete_sign_up(self, token: str, user_name: str, client_ip: Optional[str] = None) -> dict:
        """Signing up: the username chosen for a sign-up token (Google's choose_name, or a confirmed email's)."""
        body = {"token": token, "user_name": user_name, **({"client_ip": client_ip} if client_ip else {})}
        return self._req("POST", "/v1/auth/sign-up/complete", json=body)

    def verify_email(self, token: str) -> dict:
        return self._req("POST", "/v1/auth/email/verify", json={"token": token})

    def forgot_password(self, email: str) -> dict:
        return self._req("POST", "/v1/auth/password/forgot", json={"email": email})

    def reset_password(self, token: str, password: str) -> dict:
        return self._req("POST", "/v1/auth/password/reset", json={"token": token, "password": password})

    # openrds login: the device flow
    def device_start(self, device_name: str = "") -> dict:
        return self._req("POST", "/v1/auth/device", json={"device_name": device_name})

    def device_token(self, device_code: str) -> dict:
        return self._req("POST", "/v1/auth/device/token", json={"device_code": device_code})

    def device_lookup(self, user_code: str) -> dict:
        return self._req("GET", f"/v1/auth/device/{user_code}")

    def device_approve(self, user_code: str, approve: bool = True) -> dict:
        return self._req("POST", "/v1/auth/device/approve", json={"user_code": user_code, "approve": approve})

    def describe_action_log(self, kinds: Optional[list] = None, actor: Optional[str] = None,
                            ok: Optional[bool] = None, resource_id: Optional[str] = None, since: Optional[str] = None,
                            until: Optional[str] = None, limit: int = 25, offset: int = 0,
                            sort: Optional[str] = None, desc: bool = True) -> dict:
        """{"action_log": [...newest first], "total": n}: sign-ins (kind auth) and changes. `sort` (time, actor,
        action, ok, ip or place) and `desc` order them another way."""
        return self._req("GET", "/v1/action-log", params={"kind": ",".join(kinds) if kinds else None, "actor": actor,
                                                           "ok": ok, "resource_id": resource_id, "since": since,
                                                           "until": until, "limit": limit, "offset": offset,
                                                           "sort": sort, "dir": None if sort is None else
                                                           ("desc" if desc else "asc")})

    def generate_ssh_key(self, name: str, description: str = "") -> dict:
        """A new key pair made by the API: the stored key plus its private_key, returned this once."""
        return self._req("POST", "/v1/secrets/ssh-keys",
                         json={"ssh_key_name": name, "generate": True, "description": description})["ssh_key"]

    # activity
    # LAN pool backups: each workstation's retention
    def describe_lan_pool_workstations(self) -> dict:
        """{"defaults": {...}, "workstations": [...]}"""
        return self._req("GET", "/v1/lan-pool/workstations")

    def describe_lan_pool_workstation(self, name: str) -> dict:
        """One workstation; a name with no retention of its own has the defaults ("explicit": false)."""
        return self._req("GET", f"/v1/lan-pool/workstations/{name}")["workstation"]

    def modify_lan_pool_workstation(self, name: str, **kw) -> dict:
        return self._req("PUT", f"/v1/lan-pool/workstations/{name}", json=kw)["workstation"]

    def reset_lan_pool_workstation(self, name: str) -> dict:
        """Back to the defaults; its backups are never touched."""
        return self._req("DELETE", f"/v1/lan-pool/workstations/{name}")["workstation"]

    def describe_activity(self, kinds: Optional[list] = None, ok: Optional[bool] = None,
                          resource_id: Optional[str] = None, limit: int = 25, offset: int = 0) -> dict:
        """{"activity": [...newest first], "total": n}"""
        return self._req("GET", "/v1/activity", params={"kind": ",".join(kinds) if kinds else None, "ok": ok,
                                                         "resource_id": resource_id, "limit": limit, "offset": offset})

    # backups
    def create_backup(self, source_type: str, source_identifier: str, time_zone: Optional[str] = None) -> dict:
        """A backup now, named in `time_zone` (the user's own, e.g. America/New_York; else the database's, else UTC)."""
        body = {"source_type": source_type, "source_identifier": source_identifier}
        return self._req("POST", "/v1/backups", json=dict(body, time_zone=time_zone) if time_zone else body)["backup"]

    def describe_backups(self, bid: Optional[str] = None, source_type: Optional[str] = None,
                         source_identifier: Optional[str] = None) -> list[dict]:
        if bid:
            return [self._req("GET", f"/v1/backups/{bid}")["backup"]]
        return self._req("GET", "/v1/backups", params={"source_type": source_type,
                                                        "source_identifier": source_identifier})["backups"]

    def delete_backup(self, bid: str) -> dict:
        return self._req("DELETE", f"/v1/backups/{bid}")["backup"]

    def restore_db_instance_from_backup(self, bid: str, **kw) -> dict:
        return self._req("POST", f"/v1/backups/{bid}/actions/restore", json=kw)["db_instance"]

    # object storage
    def create_bucket(self, name: str, tags: Optional[dict] = None) -> dict:
        return self._req("POST", "/v1/buckets", json={"bucket_name": name, "tags": tags or {}})["bucket"]

    def describe_buckets(self, name: Optional[str] = None, include_managed: bool = False) -> list[dict]:
        if name:
            return [self._req("GET", f"/v1/buckets/{name}")["bucket"]]
        return self._req("GET", "/v1/buckets", params={"include_managed": include_managed or None})["buckets"]

    def delete_bucket(self, name: str) -> dict:
        return self._req("DELETE", f"/v1/buckets/{name}")["bucket"]

    def describe_bucket_usage(self, name: str) -> dict:
        return self._req("GET", f"/v1/buckets/{name}/usage")["usage"]

    def create_bucket_key(self, bucket: str, key_name: str, role: str = "read-only") -> dict:
        return self._req("POST", f"/v1/buckets/{bucket}/keys", json={"key_name": key_name, "role": role})["key"]

    def describe_bucket_keys(self, bucket: Optional[str] = None) -> list[dict]:
        if bucket:
            return self._req("GET", f"/v1/buckets/{bucket}/keys")["keys"]
        return self._req("GET", "/v1/bucket-keys")["keys"]

    def delete_bucket_key(self, bucket: str, key_name: str) -> dict:
        return self._req("DELETE", f"/v1/buckets/{bucket}/keys/{key_name}")

    def list_objects(self, bucket: str, prefix: str = "", token: Optional[str] = None) -> dict:
        return self._req("GET", f"/v1/buckets/{bucket}/objects", params={"prefix": prefix or None, "token": token})[
            "listing"]

    def put_object(self, bucket: str, key: str, data, content_type: str = "application/octet-stream") -> dict:
        """`data`: bytes, or a readable binary file (sent streamed)."""
        import json as _json
        body, _ = self._raw("PUT", f"/v1/buckets/{bucket}/objects/{quote(key)}", data=data, content_type=content_type)
        return _json.loads(body)["object"]

    def get_object(self, bucket: str, key: str) -> tuple[bytes, str]:
        return self._raw("GET", f"/v1/buckets/{bucket}/objects/{quote(key)}")

    def stream_object(self, bucket: str, key: str, chunk_size: int = 1 << 20):
        """(an iterator of the object's bytes, its content type), streamed; nothing is held whole in memory."""
        try:
            r = self.s.get(self.endpoint + f"/v1/buckets/{bucket}/objects/{quote(key)}", stream=True,
                           timeout=self.timeout)
        except requests.RequestException as e:
            raise OpenRDSClientError(0, "ConnectionError", f"cannot reach {self.endpoint}: {e}") from e
        if r.status_code >= 400:
            try:
                err = (r.json() or {}).get("error") or {}
            except ValueError:
                err = {}
            r.close()
            raise OpenRDSClientError.of(r.status_code, err, r.reason)

        def chunks():
            try:
                yield from r.iter_content(chunk_size)
            finally:
                r.close()
        return chunks(), r.headers.get("Content-Type", "application/octet-stream")

    def delete_object(self, bucket: str, key: str) -> dict:
        return self._req("DELETE", f"/v1/buckets/{bucket}/objects/{quote(key)}")

    # instances
    def create_db_instance(self, **kw) -> dict:
        return self._req("POST", "/v1/db-instances", json=kw)["db_instance"]

    def describe_db_instances(self, ident: Optional[str] = None, location: Optional[str] = None) -> list[dict]:
        if ident:
            return [self._req("GET", f"/v1/db-instances/{ident}")["db_instance"]]
        return self._req("GET", "/v1/db-instances", params={"location": location})["db_instances"]

    def describe_db_instance_metrics(self, ident: str, period: str = "15m") -> dict:
        return self._req("GET", f"/v1/db-instances/{ident}/metrics", params={"period": period})["metrics"]

    def describe_db_creation_log(self, ident: str, after: int = 0) -> dict:
        """What the database's create has printed from byte `after` on: text, next_offset (pass it as `after` next)
        and done (the create has ended; the log stays)."""
        return self._req("GET", f"/v1/db-instances/{ident}/creation-log", params={"after": after})["creation_log"]

    def describe_db_log_files(self, ident: str, availability_zone: Optional[str] = None) -> list[dict]:
        """A PostgreSQL instance's log files, the one being written first."""
        return self._req("GET", f"/v1/db-instances/{ident}/log-files",
                         params={"availability_zone": availability_zone})["log_files"]

    def download_db_log_file_portion(self, ident: str, name: str, before: Optional[int] = None,
                                     max_bytes: Optional[int] = None,
                                     availability_zone: Optional[str] = None) -> dict:
        """The end of a log file, or the portion ending at byte `before`: pass a portion's `start` to read the one
        before it. `text` starts at a line start."""
        import urllib.parse
        return self._req("GET", f"/v1/db-instances/{ident}/log-files/{urllib.parse.quote(name, safe='')}",
                         params={"before": before, "max_bytes": max_bytes,
                                 "availability_zone": availability_zone})["log_file"]

    def modify_db_instance(self, ident: str, **kw) -> dict:
        return self._req("PATCH", f"/v1/db-instances/{ident}", json=kw)["db_instance"]

    def delete_db_instance(self, ident: str, skip_final_snapshot: bool = False,
                           final_db_snapshot_identifier: Optional[str] = None) -> dict:
        return self._req("DELETE", f"/v1/db-instances/{ident}", params={
            "skip_final_snapshot": skip_final_snapshot,
            "final_db_snapshot_identifier": final_db_snapshot_identifier})["db_instance"]

    def instance_action(self, ident: str, action: str, **kw) -> dict:
        return self._req("POST", f"/v1/db-instances/{ident}/actions/{action}", json=kw or None)["db_instance"]

    # Data Managers: the console's calls; no `openrds` commands
    def create_data_manager(self, **kw) -> dict:
        return self._req("POST", "/v1/data-managers", json=kw)["data_manager"]

    def describe_data_managers(self, ident: Optional[str] = None, location: Optional[str] = None) -> list[dict]:
        if ident:
            return [self._req("GET", f"/v1/data-managers/{ident}")["data_manager"]]
        return self._req("GET", "/v1/data-managers", params={"location": location})["data_managers"]

    def modify_data_manager(self, ident: str, **kw) -> dict:
        return self._req("PATCH", f"/v1/data-managers/{ident}", json=kw)["data_manager"]

    def delete_data_manager(self, ident: str) -> dict:
        return self._req("DELETE", f"/v1/data-managers/{ident}")["data_manager"]

    def data_manager_action(self, ident: str, action: str) -> dict:
        return self._req("POST", f"/v1/data-managers/{ident}/actions/{action}")["data_manager"]

    def get_data_manager_certificate(self, ident: str) -> dict:
        return self._req("GET", f"/v1/data-managers/{ident}/certificate")

    def describe_data_manager_creation_log(self, ident: str, after: int = 0) -> dict:
        """What the Data Manager's create has printed from byte `after` on: text, next_offset (pass it as `after`
        next) and done (the create has ended; the log stays until the Data Manager is deleted)."""
        return self._req("GET", f"/v1/data-managers/{ident}/creation-log", params={"after": after})["creation_log"]

    def describe_orderable_data_manager_options(self, location: str) -> dict:
        return self._req("GET", f"/v1/locations/{location}/orderable-data-manager-options")[
            "orderable_data_manager_options"]

    # system containers
    def create_system_container(self, **kw) -> dict:
        return self._req("POST", "/v1/system-containers", json=kw)["system_container"]

    def describe_system_containers(self, ident: Optional[str] = None, location: Optional[str] = None) -> list[dict]:
        if ident:
            return [self._req("GET", f"/v1/system-containers/{ident}")["system_container"]]
        return self._req("GET", "/v1/system-containers", params={"location": location})["system_containers"]

    def modify_system_container(self, ident: str, **kw) -> dict:
        return self._req("PATCH", f"/v1/system-containers/{ident}", json=kw)["system_container"]

    def delete_system_container(self, ident: str, final_snapshot_identifier: Optional[str] = None) -> dict:
        return self._req("DELETE", f"/v1/system-containers/{ident}", params={
            "final_snapshot_identifier": final_snapshot_identifier})["system_container"]

    def system_container_action(self, ident: str, action: str) -> dict:
        return self._req("POST", f"/v1/system-containers/{ident}/actions/{action}")["system_container"]

    def describe_system_container_metrics(self, ident: str, period: str = "15m") -> dict:
        return self._req("GET", f"/v1/system-containers/{ident}/metrics", params={"period": period})["metrics"]

    def create_system_container_snapshot(self, **kw) -> dict:
        return self._req("POST", "/v1/system-container-snapshots", json=kw)["system_container_snapshot"]

    def describe_system_container_snapshots(self, sid: Optional[str] = None,
                                            container: Optional[str] = None) -> list[dict]:
        if sid:
            return [self._req("GET", f"/v1/system-container-snapshots/{sid}")["system_container_snapshot"]]
        return self._req("GET", "/v1/system-container-snapshots",
                         params={"system_container_identifier": container})["system_container_snapshots"]

    def delete_system_container_snapshot(self, sid: str) -> dict:
        return self._req("DELETE", f"/v1/system-container-snapshots/{sid}")["system_container_snapshot"]

    def restore_system_container_from_snapshot(self, sid: str, **kw) -> dict:
        return self._req("POST", f"/v1/system-container-snapshots/{sid}/actions/restore", json=kw)[
            "system_container"]

    def _open_console(self, path: str, cols: Optional[int] = None, rows: Optional[int] = None, *,
                      params: Optional[dict] = None):
        """A websocket-client connection to a console at `path` (messages: openrds/api/console.py). Raises
        OpenRDSClientError as the REST calls do, e.g. 409 when the machine or database isn't available."""
        import json as _json
        import urllib.parse

        import websocket
        query = params if params is not None else {"cols": cols, "rows": rows}
        url = self.endpoint.replace("http", "ws", 1) + path + "?" + urllib.parse.urlencode(query)
        auth = self.s.headers.get("Authorization")
        try:
            hdrs = [f"Authorization: {auth}"] if auth else []
            if self.s.headers.get("X-OpenRDS-Actor"):   # who opened it, for openrds-api's activity
                hdrs.append(f"X-OpenRDS-Actor: {self.s.headers['X-OpenRDS-Actor']}")
            ws = websocket.create_connection(url, header=hdrs, timeout=self.timeout)
        except websocket.WebSocketBadStatusException as e:
            try:
                err = (_json.loads(e.resp_body or b"{}").get("error") or {})
            except ValueError:
                err = {}
            raise OpenRDSClientError.of(e.status_code, err, str(e)) from None
        except (OSError, websocket.WebSocketException) as e:
            raise OpenRDSClientError(0, "ConnectionError", f"cannot reach {self.endpoint}: {e}") from e
        ws.settimeout(None)
        return ws

    def open_system_container_console(self, ident: str, cols: int = 80, rows: int = 24):
        """A shell in the machine as its login user."""
        import urllib.parse
        return self._open_console(f"/v1/system-containers/{urllib.parse.quote(ident)}/console", cols, rows)

    def open_db_instance_console(self, ident: str, cols: int = 80, rows: int = 24):
        """The database's SQL client: psql as the master user, or SQL*Plus as SYSDBA in the pluggable database."""
        import urllib.parse
        return self._open_console(f"/v1/db-instances/{urllib.parse.quote(ident)}/console", cols, rows)

    def tail_db_log_file(self, ident: str, lines: Optional[int] = None, availability_zone: Optional[str] = None):
        """Follow a PostgreSQL database's log: a websocket-client connection that sends the last `lines` lines (200
        by default, 2,000 at most), then each new line, as binary frames; then {"t": "x"} if it ends."""
        import urllib.parse
        return self._open_console(f"/v1/db-instances/{urllib.parse.quote(ident)}/log-files/tail",
                                  params={k: v for k, v in (("lines", lines), ("availability_zone", availability_zone))
                                          if v is not None})

    def describe_orderable_container_options(self, location: str) -> dict:
        return self._req("GET", f"/v1/locations/{location}/orderable-container-options")[
            "orderable_system_container_options"]

    # snapshots
    def create_db_snapshot(self, **kw) -> dict:
        return self._req("POST", "/v1/db-snapshots", json=kw)["db_snapshot"]

    def describe_db_snapshots(self, sid: Optional[str] = None, instance: Optional[str] = None,
                              snapshot_type: Optional[str] = None) -> list[dict]:
        if sid:
            return [self._req("GET", f"/v1/db-snapshots/{sid}")["db_snapshot"]]
        return self._req("GET", "/v1/db-snapshots", params={"db_instance_identifier": instance,
                                                            "snapshot_type": snapshot_type})["db_snapshots"]

    def delete_db_snapshot(self, sid: str) -> dict:
        return self._req("DELETE", f"/v1/db-snapshots/{sid}")["db_snapshot"]

    def restore_db_instance_from_db_snapshot(self, sid: str, **kw) -> dict:
        return self._req("POST", f"/v1/db-snapshots/{sid}/actions/restore", json=kw)["db_instance"]

    # secrets: ssh keys
    def import_ssh_key(self, name: str, public_key: str, description: str = "") -> dict:
        return self._req("POST", "/v1/secrets/ssh-keys",
                         json={"ssh_key_name": name, "public_key": public_key, "description": description})["ssh_key"]

    def describe_ssh_keys(self, name: Optional[str] = None) -> list[dict]:
        if name:
            return [self._req("GET", f"/v1/secrets/ssh-keys/{name}")["ssh_key"]]
        return self._req("GET", "/v1/secrets/ssh-keys")["ssh_keys"]

    def modify_ssh_key(self, name: str, description: str) -> dict:
        return self._req("PATCH", f"/v1/secrets/ssh-keys/{name}", json={"description": description})["ssh_key"]

    def delete_ssh_key(self, name: str) -> dict:
        return self._req("DELETE", f"/v1/secrets/ssh-keys/{name}")

    # parameter groups
    def create_db_parameter_group(self, **kw) -> dict:
        return self._req("POST", "/v1/db-parameter-groups", json=kw)["db_parameter_group"]

    def describe_db_parameter_groups(self, name: Optional[str] = None) -> list[dict]:
        if name:
            return [self._req("GET", f"/v1/db-parameter-groups/{name}")["db_parameter_group"]]
        return self._req("GET", "/v1/db-parameter-groups")["db_parameter_groups"]

    def modify_db_parameter_group(self, name: str, parameters: list[dict]) -> dict:
        return self._req("PATCH", f"/v1/db-parameter-groups/{name}", json={"parameters": parameters})[
            "db_parameter_group"]

    def reset_db_parameter_group(self, name: str, reset_all: bool = False, names: Optional[list] = None) -> dict:
        return self._req("POST", f"/v1/db-parameter-groups/{name}/actions/reset",
                         json={"reset_all_parameters": reset_all, "parameter_names": names or []})["db_parameter_group"]

    def delete_db_parameter_group(self, name: str) -> dict:
        return self._req("DELETE", f"/v1/db-parameter-groups/{name}")

    def describe_db_parameters(self, name: str, source: Optional[str] = None) -> list[dict]:
        return self._req("GET", f"/v1/db-parameter-groups/{name}/parameters", params={"source": source})["parameters"]

    # misc
    def describe_locations(self, health: bool = False) -> list[dict]:
        return self._req("GET", "/v1/locations", params={"health": health})["locations"]

    # locations an administrator adds, sees, changes, deletes and detaches (the file's are shown, and locked)
    def describe_location(self, name: str) -> dict:
        return self._req("GET", f"/v1/locations/{name}")["location"]

    def warm_images(self, name: str, engines: Optional[list[str]] = None) -> dict:
        """Queue the caching of a location's engine images (administrators); the images.warm operation."""
        return self._req("POST", f"/v1/locations/{name}/warm-images", json={"engines": engines or None})["operation"]

    def describe_image_warm_log(self, name: str, after: int = 0) -> dict:
        return self._req("GET", f"/v1/locations/{name}/warm-images", params={"after": after})["image_warm_log"]

    def create_location(self, **kw) -> dict:
        return self._req("POST", "/v1/locations", json=kw)["location"]

    def modify_location(self, name: str, **kw) -> dict:
        return self._req("PATCH", f"/v1/locations/{name}", json=kw)["location"]

    def delete_location(self, name: str) -> dict:
        return self._req("DELETE", f"/v1/locations/{name}")["location"]

    def detach_location(self, name: str) -> dict:
        return self._req("POST", f"/v1/locations/{name}/detach")["location"]

    def describe_location_inventory(self, name: str) -> dict:
        return self._req("GET", f"/v1/locations/{name}/inventory")["inventory"]

    # cloud accounts and the hosts made at them (administrators)
    def describe_cloud_accounts(self) -> list[dict]:
        return self._req("GET", "/v1/cloud-accounts")["cloud_accounts"]

    def create_cloud_account(self, **kw) -> dict:
        return self._req("POST", "/v1/cloud-accounts", json=kw)["cloud_account"]

    def check_cloud_account(self, name: str) -> dict:
        return self._req("POST", f"/v1/cloud-accounts/{name}/check")["check"]

    def delete_cloud_account(self, name: str) -> dict:
        return self._req("DELETE", f"/v1/cloud-accounts/{name}")["cloud_account"]

    def describe_cloud_options(self, account: str, region: str) -> dict:
        return self._req("GET", f"/v1/cloud-accounts/{account}/options", params={"region": region})["options"]

    def describe_cloud_hosts(self) -> dict:
        return self._req("GET", "/v1/cloud-hosts")

    def describe_cloud_host(self, host: str) -> dict:
        return self._req("GET", f"/v1/cloud-hosts/{host}")["cloud_host"]

    def create_cloud_hosts(self, **kw) -> dict:
        return self._req("POST", "/v1/cloud-hosts", json=kw)

    def retry_cloud_host(self, host: str) -> dict:
        return self._req("POST", f"/v1/cloud-hosts/{host}/retry")["cloud_host"]

    def delete_cloud_host(self, host: str, confirm: str) -> dict:
        return self._req("DELETE", f"/v1/cloud-hosts/{host}", params={"confirm": confirm})["cloud_host"]

    # metros: where locations are (IATA codes); writes are an administrator's
    def describe_metros(self) -> list[dict]:
        return self._req("GET", "/v1/metros")["metros"]

    def create_metro(self, **kw) -> dict:
        return self._req("POST", "/v1/metros", json=kw)["metro"]

    def delete_metro(self, code: str) -> dict:
        return self._req("DELETE", f"/v1/metros/{code}")["metro"]

    def describe_db_engine_versions(self, location: Optional[str] = None) -> list[dict]:
        return self._req("GET", "/v1/engine-versions", params={"location": location})["db_engine_versions"]

    def describe_db_extensions(self, engine_version: str) -> list[dict]:
        """The extensions a PostgreSQL major offers: name, the library to preload (or None) and whether it is needed."""
        for v in self.describe_db_engine_versions():
            if v.get("engine") == "postgres" and v.get("engine_version") == str(engine_version):
                return v.get("extensions", [])
        return []

    def describe_orderable_db_instance_options(self, location: str, engine: str = "postgres") -> list[dict]:
        return self._req("GET", f"/v1/locations/{location}/orderable-instance-options", params={"engine": engine})[
            "orderable_db_instance_options"]

    def describe_events(self, source_type=None, source_identifier=None, max_records=100) -> list[dict]:
        return self._req("GET", "/v1/events", params={"source_type": source_type,
                                                      "source_identifier": source_identifier,
                                                      "max_records": max_records})["events"]

    def describe_worker(self) -> dict:
        """The server's job worker: name, host, started_at, threads, running (its jobs now), loops (its periodic loops'
        last and next runs) and daily_backups (each database's next daily backup)."""
        return self._req("GET", "/v1/worker")["worker"]

    def run_daily_backup_pass(self, as_of: Optional[str] = None) -> dict:
        """The daily backup pass as of `as_of` (e.g. "2026-12-09T03:00:00Z"; now when None): the test clock of a dev
        or lab install, for administrators. as_of, started (the backups it started), expired (those it deleted)."""
        return self._req("POST", "/v1/daily-backup-pass", json={"as_of": as_of} if as_of else {})

    def list_operations(self, resource: Optional[str] = None, state: Optional[list[str]] = None,
                        max_records: int = 100) -> list[dict]:
        """Operations newest first; with `state` (e.g. ["pending", "running"]), in the order workers take them."""
        params = {"max_records": max_records, **({"resource": resource} if resource else {}),
                  **({"state": ",".join(state)} if state else {})}
        return self._req("GET", "/v1/operations", params=params)["operations"]

    def get_operation(self, op_id: str) -> dict:
        return self._req("GET", f"/v1/operations/{op_id}")["operation"]

    def list_tags(self, rtype: str, ident: str) -> dict:
        return self._req("GET", f"/v1/{rtype}/{ident}/tags")["tags"]

    def add_tags(self, rtype: str, ident: str, tags: dict) -> dict:
        return self._req("POST", f"/v1/{rtype}/{ident}/tags", json={"tags": tags})["tags"]

    def remove_tags(self, rtype: str, ident: str, keys: list[str]) -> dict:
        return self._req("DELETE", f"/v1/{rtype}/{ident}/tags", json={"tag_keys": keys})["tags"]

    # waiters
    def wait(self, check, delay: float = 15, max_attempts: int = 240):
        for _ in range(max_attempts):
            done, value = check()
            if done:
                return value
            time.sleep(delay)
        raise OpenRDSClientError(0, "WaiterTimeout", "max attempts exceeded")
